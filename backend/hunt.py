"""Issue hunt: a run that searches a site for its most serious, provable
content problems instead of measuring every page (the run's ``mode``).

Crawling is cheap and model requests are not, so the hunt reads widely and
spends requests only where problems are likely:

1. Survey (no model): every page's facts (numbers with units, prices),
   how many pages link to it, and signs of trouble (dated promises, risky
   instructions).
2. Clusters, each scored likelihood × stakes × reach: the same fact given
   different values on different pages; pages on the same topic (titles by
   keywords, or embeddings); translations whose numbers differ from their
   original; dated promises; risky instructions.
3. Review: the Content Integrity Reviewer reads the top clusters (the
   budget, 50 by default), one request each, and says for every comparison
   whether the statements share a scope (product, version, plan, platform);
   when they may not, the finding goes to review. A firm High or Medium
   finding earns a follow-up: the other pages that state the same fact, or
   translate the pages, are read against it.
4. Candidates are verified and coded as in a full audit (``integrity.py``)
   and land in Findings for triage. A hunt has no site score: it looked
   where problems were likely, not everywhere.
"""

import asyncio
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urldefrag
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

import claims as claim_groups
import embeddings
import integrity
import review
from catalog import CATEGORY_CODES
from models import AuditRun, HelpCenter, IntegrityFinding, Page
from scope import Root

KEY = "content_integrity"  # the stage and agent assignment the review uses
MAX_PAGES = 6  # pages per cluster
FOLLOW_UPS = 10  # clusters around firm findings, on top of the budget
TEXT_BUDGET = 30_000  # characters of page text per request, shared by the cluster's pages
MIN_TEXT = 4_000  # per page, however many share the request
LISTED_AFTER = 25  # clusters past the budget kept on the run, to show what was next in line
STALE_YEARS = 1  # a promise dated this many years before the run is outdated
TOKENS_PER_CLUSTER = 15_000  # for the Run audit screen's estimate
LIKELIHOOD = {"values": 1.0, "translation": 0.8, "similar": 0.6, "risky": 0.5, "stale": 0.4}
GENERIC = 12  # a subject shared by more pages than this is probably generic ("takes 5 minutes")

NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
# unit -> (kind, factor to a common base), so "24 hours" and "1 day" agree
UNITS = {
    **dict.fromkeys(("second", "seconds", "sec", "secs"), ("time", 1)),
    **dict.fromkeys(("minute", "minutes", "min", "mins"), ("time", 60)),
    **dict.fromkeys(("hour", "hours", "hr", "hrs"), ("time", 3600)),
    **dict.fromkeys(("day", "days"), ("time", 86400)),
    **dict.fromkeys(("week", "weeks"), ("time", 604800)),
    **dict.fromkeys(("month", "months"), ("time", 2592000)),
    **dict.fromkeys(("year", "years"), ("time", 31536000)),
    **{u: ("size", f) for u, f in (("kb", 1e3), ("mb", 1e6), ("gb", 1e9), ("tb", 1e12))},
    **dict.fromkeys(("character", "characters", "chars"), ("characters", 1)),
    **dict.fromkeys(("%", "percent"), ("percent", 1)),
    **{u: ("count", 1) for u in ("user", "users", "seat", "seats", "request", "requests", "call", "calls",
                                 "attempt", "attempts", "file", "files", "item", "items", "record", "records",
                                 "license", "licenses", "device", "devices", "member", "members", "times")},
}  # fmt: skip
_UNIT = "|".join(sorted(map(re.escape, UNITS), key=len, reverse=True))
FACT = re.compile(rf"(?<![\w.])({NUMBER})\s?({_UNIT})(?!\w)", re.I)
MONEY = re.compile(rf"([$€£])\s?({NUMBER})")
SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
QUALIFIERS = {"up", "only", "than", "more", "less", "least", "most", "after", "before", "within", "about", "each",
              "per", "every", "all", "any", "will", "must", "may", "over", "under", "into", "next"}  # fmt: skip
SUBJECT_WORDS = 3  # content words before the number that name what it measures

STAKES = re.compile(
    r"\b(secur\w*|passwords?|credentials?|authenticat\w*|permissions?|encrypt\w*|privacy|gdpr|hipaa|complian\w*|"
    r"billing|pric\w*|fees?|refunds?|payments?|invoices?|subscriptions?|retention|retain\w*|delet\w*|backups?|"
    r"restor\w*|data loss|sla|uptime|limits?|quotas?|api keys?|tokens?|warrant\w*|safety|recall\w*)\b",
    re.I,
)
DATED = re.compile(
    r"\b(coming soon|will be (?:available|released|launched|retired|deprecated|removed)|(?:planned|scheduled|"
    r"expected) for|available (?:in|from)|beta|early access|new in|as of)\b[^.!?\n]{0,60}?\b((?:19|20)\d{2})\b",
    re.I,
)
RISKY = re.compile(
    r"chmod\s+(?:-R\s+)?777|verify\s*=\s*False|(?:ssl_?verify|strict-ssl|sslVerify)\s*[=:]?\s*false|"
    r"--insecure\b|disabl\w*\s+(?:the\s+)?(?:ssl|tls|certificate)\s+(?:verification|validation|checks?)|"
    r"set-executionpolicy\s+(?:unrestricted|bypass)|setenforce\s+0|curl\s[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b|"
    r"disabl\w*\s+(?:the\s+|your\s+)?(?:firewall|antivirus)|0\.0\.0\.0/0|"
    r"(?:share|send|email)\s+(?:us\s+)?your\s+(?:password|api key|credentials)",
    re.I,
)

TASK = (
    "You're hunting for the most serious content problems on this help center. The pages below (P1…) were "
    "picked because of the signal given first. Find content-integrity issues, above all contradictions between "
    "the pages: statements that can't all be true for the same customer, product, version, plan and locale. "
    "Also log outdated content, instructions that can't work and risky advice. Log only problems a customer "
    "would be hurt by; return [] when the pages are fine, which is common.\n\n"
    "Contradictions are only real within one scope. For every issue quoting more than one page, set same_scope "
    "to true only when the quoted statements apply to the same product, version, plan, platform and audience; "
    "when they could be about different ones, set it false."
)
FOLLOW_UP = (
    'An earlier review of other pages found: "{title}". {why}\n'
    "Check whether these pages repeat that problem, contradict it, or show which statement is right. Quote every "
    "page where the problem appears."
)
FINDING = integrity.ISSUE[:-1] + ', "same_scope": true|false}'
NOT_SAME_SCOPE = "The reviewer couldn't confirm the statements apply to the same product, version or plan."


# ── Survey ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fact:
    """A number a page states about something: "kept for 30 days"."""

    kind: str  # time, size, count, percent, characters, money:$
    key: frozenset[str]  # the words before it that say what it measures
    value: float  # in the kind's base unit
    sentence: str
    words: str  # the words as written, for titles


def _key_words(before: str) -> tuple[frozenset[str], str]:
    raw = re.findall(r"[^\W\d_][\w'-]*", before)
    picked: list[str] = []
    for w in reversed(raw):
        if stem := _stem(w):
            picked.append(stem)
        if len(picked) == SUBJECT_WORDS:
            break
    return frozenset(picked), " ".join(raw[-5:])


def _stem(word: str) -> str:
    """Crude on purpose: files/file, deleted/delete, plans/plan agree; stopwords and qualifiers drop out."""
    w = word.lower()
    if w in claim_groups.STOPWORDS or w in QUALIFIERS:
        return ""
    if len(w) > 3 and w.endswith("s"):
        w = w[:-1]
    return w[:5]


def facts(text: str) -> list[Fact]:
    """The page's numbers with units or currencies, each with what it measures."""
    out = []
    for m in SENTENCE.finditer(text):
        sentence = m.group().strip()
        for found in FACT.finditer(sentence):
            kind, factor = UNITS[found.group(2).lower()]
            key, said = _key_words(sentence[: found.start()])
            if len(key) >= 2:
                out.append(Fact(kind, key, _number(found.group(1)) * factor, sentence[:300], said))
        for found in MONEY.finditer(sentence):
            key, said = _key_words(sentence[: found.start()])
            if len(key) >= 2:
                out.append(Fact(f"money:{found.group(1)}", key, _number(found.group(2)), sentence[:300], said))
    return out


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def numbers(text: str) -> Counter:
    """Every number in the text, for comparing a translation with its original."""
    return Counter(_number(n) for n in re.findall(rf"(?<![\w.]){NUMBER}(?![\w])", text))


def inbound(pages: list[Page]) -> Counter:
    """How many links in the pages' main content point at each URL."""
    counts: Counter = Counter()
    for p in pages:
        for link in p.content.get("links", []):
            counts[urldefrag(link["url"])[0]] += 1
    return counts


# ── Clusters ─────────────────────────────────────────────────────────────────


@dataclass
class Cluster:
    kind: str  # LIKELIHOOD's keys, or follow-up
    title: str  # shown on the audit page
    signal: str  # why the pages were picked; sent to the reviewer
    pages: list[Page]
    likelihood: float
    related: list[Page] = field(default_factory=list)  # read in a follow-up when this cluster finds something
    score: float = 0.0
    status: str = "pending"  # pending | reviewing | reviewed | failed
    findings: int = 0
    follow_up: bool = False

    def row(self, roots: dict[UUID, Root]) -> dict:
        return {
            "kind": self.kind,
            "title": self.title,
            "signal": self.signal[:400],
            "score": round(self.score, 2),
            "pages": [{"page_id": str(p.id), "slug": integrity.slug(p, roots[p.help_center_id])} for p in self.pages],
            "status": self.status,
            "findings": self.findings,
            "follow_up": self.follow_up,
        }


def score(cluster: Cluster, links_in: Counter) -> float:
    """Likelihood of a problem × what's at stake × how many readers it reaches."""
    stakes = 1.5 if STAKES.search(f"{cluster.title} {cluster.signal}") else 1.0
    centers = len({p.help_center_id for p in cluster.pages})
    links = sum(links_in[p.url] for p in cluster.pages)
    reach = 1 + 0.15 * math.log2(1 + links) + 0.1 * (len(cluster.pages) - 1) + 0.2 * (centers - 1)
    return cluster.likelihood * stakes * reach


def _clip(text: str, n: int = 140) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _by_reach(pages: list[Page], links_in: Counter) -> list[Page]:
    return sorted(pages, key=lambda p: (-links_in[p.url], p.path))


def value_clusters(pages: list[Page], links_in: Counter) -> list[Cluster]:
    """One fact, different values, on different pages of one help center."""
    found: dict[tuple, list[tuple[Page, Fact]]] = defaultdict(list)
    for p in pages:
        for f in facts(p.content.get("text", "")):
            found[(p.help_center_id, f.kind, f.key)].append((p, f))
    out = []
    for stated in found.values():
        by_value: dict[float, list[tuple[Page, Fact]]] = defaultdict(list)
        for p, f in stated:
            by_value[f.value].append((p, f))
        on_pages = {p.id for p, _ in stated}
        if len(by_value) < 2 or len(on_pages) < 2:
            continue
        # One page per value first, the most linked-to, then the rest.
        picked: list[Page] = []
        shown: list[tuple[Page, Fact]] = []
        for _, items in sorted(by_value.items(), key=lambda kv: -len(kv[1])):
            p, f = min(items, key=lambda pf: (-links_in[pf[0].url], pf[0].path))
            if p not in picked:
                picked.append(p)
                shown.append((p, f))
        rest = _by_reach([p for p in {p.id: p for p, _ in stated}.values() if p not in picked], links_in)
        picked = (picked + rest)[:MAX_PAGES]
        said = shown[0][1].words
        signal = f"{len(by_value)} different values for the same thing on {len(on_pages)} pages: " + "; ".join(
            f'"{_clip(f.sentence)}"' for _, f in shown[:4]
        )
        likelihood = LIKELIHOOD["values"] * (0.5 if len(on_pages) > GENERIC else 1.0)
        related = [p for p in {p.id: p for p, _ in stated}.values() if p not in picked]
        out.append(Cluster("values", f"Different values: “{said} …”", signal, picked, likelihood, related))
    return out


def similar_clusters(groups: list[list[Page]], links_in: Counter) -> list[Cluster]:
    """Pages on the same topic: copies drift apart."""
    out = []
    for group in groups:
        distinct = {p.content_hash for p in group}
        if len(group) < 2 or len(distinct) < 2:  # identical copies can't contradict each other
            continue
        ranked = _by_reach(group, links_in)
        titles = list(dict.fromkeys(p.title for p in ranked if p.title))
        likelihood = LIKELIHOOD["similar"] * (0.5 if len(group) > GENERIC else 1.0)
        signal = f"{len(group)} pages cover the same topic: " + "; ".join(f'"{_clip(t, 80)}"' for t in titles[:5])
        out.append(Cluster("similar", f"Same topic: “{_clip(titles[0] if titles else ranked[0].path, 80)}”",
                           signal, ranked[:MAX_PAGES], likelihood, ranked[MAX_PAGES:]))  # fmt: skip
    return out


def translation_clusters(pairs: list[tuple[Page, Page]]) -> list[Cluster]:
    """A translation whose numbers differ from its original's: changed in one, not the other."""
    out = []
    for orig, trans in pairs:
        a, b = numbers(orig.content.get("text", "")), numbers(trans.content.get("text", ""))
        only_a, only_b = a - b, b - a
        differing = sum(only_a.values()) + sum(only_b.values())
        total = sum(a.values()) + sum(b.values())
        if differing < 2 or not total or differing / total < 0.2:
            continue

        def listed(c: Counter) -> str:
            return ", ".join(f"{v:g}" for v in list(c)[:6]) or "none"

        signal = (
            f"The translation's numbers differ from its original's: only in the original {listed(only_a)}; "
            f"only in the translation {listed(only_b)}"
        )
        likelihood = LIKELIHOOD["translation"] * min(1.0, 2 * differing / total)
        out.append(Cluster("translation", f"Translation differs: “{_clip(trans.title or trans.path, 80)}”", signal,
                           [orig, trans], likelihood))  # fmt: skip
    return out


def flagged_clusters(pages: list[Page], year: int) -> list[Cluster]:
    """Single pages with a promise dated in the past, or risky instructions."""
    out = []
    for p in pages:
        text = p.content.get("text", "")
        dated = [m for m in DATED.finditer(text) if int(m.group(2)) <= year - STALE_YEARS]
        if dated:
            signal = "Dated statements: " + "; ".join(f'"{_clip(m.group(0))}"' for m in dated[:3])
            out.append(Cluster("stale", f"Dated: “{_clip(p.title or p.path, 80)}”", signal, [p], LIKELIHOOD["stale"]))
        if risky := RISKY.search(text):
            start = max(0, risky.start() - 80)
            signal = f'Possibly risky instruction: "{_clip(text[start : risky.end() + 40], 200)}"'
            out.append(Cluster("risky", f"Risky instruction: “{_clip(p.title or p.path, 80)}”", signal, [p],
                               LIKELIHOOD["risky"]))  # fmt: skip
    return out


async def topic_groups(
    pages_by_center: dict[UUID, list[Page]], embedder: embeddings.Embedder | None, log
) -> tuple[list[list[Page]], str]:
    """Pages on the same topic, per help center: by embeddings of title and opening, else by title keywords."""
    by_id = {p.id: p for ps in pages_by_center.values() for p in ps}

    def as_claims(ps: list[Page]) -> list[claim_groups.Claim]:
        lead = [f"{p.title}\n{p.content.get('text', '')[:400]}" for p in ps]
        return [
            claim_groups.Claim(p.id, p.url, p.path, p.help_center_id, p.title, s) for p, s in zip(ps, lead, strict=True)
        ]

    groups: list[list[claim_groups.Claim]] = []
    method = "title keywords"
    if embedder is not None:
        try:
            for ps in pages_by_center.values():
                found = as_claims(ps)
                vectors = await embedder.embed([c.statement for c in found]) if found else []
                groups += claim_groups.embedding_groups(found, vectors)
            method = f"embeddings ({embedder.label})"
        except embeddings.EmbeddingError as exc:
            log("survey", "warn", f"Embedding failed ({exc}); matching topics by title keywords instead.")
            groups = []
    if method == "title keywords":
        for ps in pages_by_center.values():
            groups += claim_groups.keyword_groups([c for c in as_claims(ps) if c.subject.strip()])
    return [[by_id[c.page_id] for c in g] for g in groups if len(g) > 1], method


def siblings(pairs: list[tuple[Page, Page]]) -> dict[UUID, list[Page]]:
    """Each page's counterparts in the other help centers."""
    out: dict[UUID, list[Page]] = defaultdict(list)
    for orig, trans in pairs:
        out[orig.id].append(trans)
        out[trans.id].append(orig)
    return out


def ranked(clusters: list[Cluster], links_in: Counter, kin: dict[UUID, list[Page]]) -> list[Cluster]:
    """Scored, best first; one cluster per set of pages; translations of a cluster's pages join its follow-up."""
    seen: set[frozenset] = set()
    out = []
    for c in clusters:
        c.score = score(c, links_in)
    for c in sorted(clusters, key=lambda c: (-c.score, c.title)):
        pages = frozenset(p.id for p in c.pages)
        if pages in seen:
            continue
        seen.add(pages)
        extra = [s for p in c.pages for s in kin.get(p.id, []) if s not in c.pages and s not in c.related]
        c.related = list({p.id: p for p in c.related + extra}.values())
        out.append(c)
    return out


KIND_LABELS = {
    "values": "different values",
    "similar": "same topic",
    "translation": "translations that differ",
    "stale": "dated statements",
    "risky": "risky instructions",
}


# ── The run ──────────────────────────────────────────────────────────────────


def stage_labels(sample: bool) -> list[tuple[str, str]]:
    """A hunt's stages after discovery."""
    return [*([("sample", "Plan the sample")] if sample else []), ("crawl", "Crawl"),
            ("survey", "Find likely problems"), (KEY, "Review top clusters")]  # fmt: skip


def scoped(raw: list[dict]) -> list[dict]:
    """A comparison the reviewer couldn't place in one scope goes to review, not firm."""
    out = []
    for item in raw:
        if item.get("same_scope") is False and item.get("tier") == "firm":
            item = {**item, "tier": "review", "tier_reason": NOT_SAME_SCOPE}
        out.append(item)
    return out


def material(cluster: Cluster, roots: dict[UUID, Root]) -> tuple[str, dict[str, tuple[Page, Root]]]:
    refs = {f"P{i}": (p, roots[p.help_center_id]) for i, p in enumerate(cluster.pages, 1)}
    limit = max(MIN_TEXT, TEXT_BUDGET // len(cluster.pages))
    blocks = []
    for ref, (p, root) in refs.items():
        text = p.content.get("text", "")
        cut = text[:limit] + ("\n[… text cut]" if len(text) > limit else "")
        blocks.append(f'### {ref} · {root.name} ({root.language}) · {integrity.slug(p, root)} · "{p.title}"\n{cut}')
    return f"Signal: {cluster.signal}\n\n" + "\n\n".join(blocks), refs


def adopt(candidates: list[integrity.Candidate], found: list[integrity.Candidate]) -> None:
    """Add a follow-up's candidates; one that restates an earlier finding across more pages replaces it."""
    for c in found:
        for i, old in enumerate(candidates):
            if old.category == c.category and old.keys() & c.keys():
                if len(c.quotes) > len(old.quotes):
                    candidates[i] = c
                break
        else:
            candidates.append(c)


async def run_hunt(db: Session, run: AuditRun, rec, checkpoint, record_stats) -> None:
    """The survey and review stages of an issue hunt."""
    config = (run.hunt or {}).get("config", {})
    budget = int(config.get("clusters", 50))
    stop_after = config.get("stop_after_high")
    db.execute(delete(IntegrityFinding).where(IntegrityFinding.run_id == run.id))
    site = run.site
    centers = db.scalars(select(HelpCenter).where(HelpCenter.site_id == site.id).order_by(HelpCenter.position)).all()
    every_root = [Root(c.id, c.name, c.url, c.language, c.is_primary) for c in centers]
    wanted = {str(i) for i in (run.help_center_ids or [])} or {str(c.id) for c in centers}
    roots = [r for r in every_root if str(r.id) in wanted]
    by_id = {r.id: r for r in roots}
    pages_by_center: dict[UUID, list[Page]] = defaultdict(list)
    for p in db.scalars(
        select(Page).where(Page.run_id == run.id, Page.http_status == 200, Page.help_center_id.in_(list(by_id)))
    ):
        if p.word_count >= 30:
            pages_by_center[p.help_center_id].append(p)
    for ps in pages_by_center.values():
        ps.sort(key=lambda p: p.path)
    pages = [p for r in roots for p in pages_by_center[r.id]]

    # Survey: no model, only embeddings when the site matches statements by them.
    rec.stage("survey", status="running", done=0, total=len(pages), detail="")
    links_in = inbound(pages)
    pairs = [
        pair
        for other, original in integrity.pairings(roots)
        for pair in integrity.counterparts(pages_by_center[original.id], original, pages_by_center[other.id], other)
    ] if len(roots) > 1 else []  # fmt: skip
    embedder = embeddings.choose(db, run.organization_id, site.claim_matching or "auto")
    groups, method = await topic_groups(pages_by_center, embedder, rec.log)
    await checkpoint()
    clusters = ranked(
        value_clusters(pages, links_in)
        + similar_clusters(groups, links_in)
        + translation_clusters(pairs)
        + flagged_clusters(pages, datetime.now(UTC).year),
        links_in,
        siblings(pairs),
    )
    kinds = Counter(c.kind for c in clusters)
    found_line = ", ".join(f"{n:,} {KIND_LABELS[k]}" for k, n in kinds.most_common()) or "nothing to compare"
    rec.stage("survey", status="done", done=len(pages), total=len(pages),
              detail=f"{len(clusters):,} clusters from {len(pages):,} pages: {found_line}")  # fmt: skip
    rec.log("survey", "info", f"Surveyed {len(pages):,} pages; topics matched by {method}. {len(clusters):,} "
                              f"clusters: {found_line}.")  # fmt: skip
    for c in clusters[:budget]:
        rec.log("survey", "detail", f"{c.score:.2f} · {c.title} · {len(c.pages)} pages")

    top = clusters[:budget]
    shown = clusters[: budget + LISTED_AFTER]
    follow_ups: list[Cluster] = []

    def save(stopped: str = "") -> None:
        rows = [c.row(by_id) for c in shown + follow_ups]
        run.hunt = {**(run.hunt or {}), "method": method, "found": len(clusters), "clusters": rows,
                    **({"stopped": stopped} if stopped else {})}  # fmt: skip

    save()
    try:
        agent = review.load_agent(db, run.organization_id, (site.agent_assignments or {}).get(KEY))
    except review.AgentUnavailable as exc:
        rec.stage(KEY, status="skipped", detail=f"Not reviewed: {exc}")
        rec.log(KEY, "warn", f"No review: {exc}. The likely problem areas are listed on the audit page.")
        db.commit()
        return

    site_categories = set(site.integrity_categories or CATEGORY_CODES)
    enabled = site_categories if run.integrity_categories is None else set(run.integrity_categories)
    focus = dict(site_focus=site.focus or "", run_focus=run.focus or "")
    task = review.instructions(KEY, task=integrity._with_categories(TASK, enabled), fmt=FINDING, **focus)
    reviewer = review.Review(db, run, KEY, agent, rec.log, lambda d, t: None, checkpoint)
    candidates: list[integrity.Candidate] = []
    queue = list(top)
    reviewed: set[UUID] = set()
    stopped = ""
    total = len(top)
    rec.stage(KEY, status="running", done=0, total=total, detail=f"{agent.name} · {agent.model}")
    rec.log(KEY, "info", f"{agent.name} reviews the top {len(top):,} of {len(clusters):,} clusters, one request "
                         f"each, plus up to {FOLLOW_UPS} follow-ups on what it finds.")  # fmt: skip

    def high() -> int:
        return sum(1 for c in candidates if c.severity == "High" and c.tier == "firm")

    def next_cluster() -> Cluster | None:
        nonlocal stopped
        if stop_after and high() >= stop_after:
            stopped = stopped or f"stopped early: {high()} firm High findings reached the goal of {stop_after}"
        if stopped or reviewer.tally.status == "stopped":
            return None
        cluster = next((f for f in follow_ups if f.status == "pending"), None) or (queue.pop(0) if queue else None)
        if cluster:
            cluster.status = "reviewing"
        return cluster

    async def one(cluster: Cluster) -> None:
        nonlocal total
        text, refs = material(cluster, by_id)
        raw = await reviewer.ask(cluster.title, text, task)
        if raw is None:
            cluster.status = "failed"
            reviewer.failed()
            return
        reviewer.tally.failing = 0
        found, bad = integrity.verify(scoped(integrity._dicts(raw)), refs, enabled)
        if bad:
            rec.log(KEY, "detail", f"{cluster.title}: {bad} malformed or out-of-scope candidate(s) dropped.")
        cluster.status, cluster.findings = "reviewed", len(found)
        reviewed.update(p.id for p in cluster.pages)
        if cluster.follow_up:
            adopt(candidates, found)
        else:
            candidates.extend(found)
        hits = [c for c in found if c.tier == "firm" and c.severity in ("High", "Medium")]
        if hits and not cluster.follow_up and len(follow_ups) < FOLLOW_UPS:
            more = [p for p in cluster.related if p.id not in reviewed][: MAX_PAGES - 2]
            if more:
                hit = hits[0]
                quoted = {q["page_id"] for q in hit.quotes}
                base = [p for p in cluster.pages if str(p.id) in quoted][:2]
                follow = Cluster(
                    "follow-up", f"Follow-up: {hit.title}", FOLLOW_UP.format(title=hit.title, why=hit.why),
                    base + more, 1.0, follow_up=True, score=cluster.score,
                )  # fmt: skip
                follow_ups.append(follow)
                total += 1
                rec.log(KEY, "info", f"Found “{hit.title}”; following up on {len(more)} related pages.")

    async def worker() -> None:
        while (cluster := next_cluster()) is not None:
            await one(cluster)
            rec.stage(KEY, done=sum(1 for c in shown + follow_ups if c.status in ("reviewed", "failed")),
                      total=total, detail=_progress(agent.name, candidates, high()))  # fmt: skip
            save()
            db.commit()

    workers = [asyncio.create_task(worker()) for _ in range(review.AGENT_CONCURRENCY)]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for w in workers:
            w.cancel()
        raise

    tally = reviewer.tally
    if tally.errors and not tally.answered:  # nothing reviewed: no answer isn't a clean bill
        save(tally.note or "the reviewer failed")
        record_stats(agent, tally)
        detail = f"{agent.name} didn't review this hunt: {tally.errors:,} failed request(s). See the run log."
        rec.stage(KEY, status="failed", detail=detail)
        rec.log(KEY, "error", detail)
        db.commit()
        return
    for c in shown + follow_ups:
        if c.status == "reviewing":
            c.status = "pending"
    findings, _ = integrity.assign(db, run, integrity.merge(candidates), set())  # a hunt resolves nothing
    names = {str(c.id): c.name for c in centers}
    for f in findings:
        f.locale = integrity.locale_label(f.help_center_ids, names, f.category)
        f.agent_id, f.agent_name = agent.id, agent.name
        db.add(f)
    clean = not findings and not tally.errors
    run.triage = {"status": "confirmed", "confirmed_at": None} if clean else {"status": "pending"}
    done = sum(1 for c in shown + follow_ups if c.status == "reviewed")
    run.metrics = {
        **(run.metrics or {}),
        "integrity": integrity.metrics(findings, [], confirmed=clean),
        "hunt": {"clusters": len(clusters), "reviewed": done, "follow_ups": len(follow_ups),
                 "findings": len(findings), "high": sum(1 for f in findings if f.severity == "High"),
                 "stopped": stopped},
    }  # fmt: skip
    save(stopped)
    tally.findings = len(findings)
    record_stats(agent, tally)
    summary = (
        f"{agent.name}: {len(findings):,} candidates ({run.metrics['hunt']['high']:,} High) from {done:,} clusters"
    )
    if follow_ups:
        summary += f" ({len(follow_ups):,} follow-ups)"
    if stopped:
        summary += f"; {stopped}"
    if tally.note:
        summary += f"; {tally.note}"
    if tally.errors:
        summary += f"; {tally.errors:,} failed requests"
    rec.stage(KEY, status="done", done=done, total=done, detail=summary)
    rec.log(KEY, "info", f"{summary}; {tally.tokens:,} tokens. Triage before anything is counted.")
    db.commit()


def _progress(name: str, candidates: list[integrity.Candidate], high: int) -> str:
    return f"{name} · {len(candidates):,} candidates so far ({high:,} firm High)"
