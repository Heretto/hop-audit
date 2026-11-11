"""Sites and their help centers, scoped to the caller's organization."""

from dataclasses import asdict
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from hop_core.api.dependencies import CurrentUserContext, get_current_active_user_with_org
from hop_core.db import get_db
from hop_core.models.agent import Agent
from hop_core.models.credential import Credential
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

import discovery
from catalog import AGENT_ANALYSES
from embeddings import PROVIDERS
from models import AuditRun, HelpCenter, OrgSetup, Site
from schemas.run import RunSummary, SiteListItem
from schemas.site import DetectRequest, SiteIn, SiteOut, SiteSummary

router = APIRouter(prefix="/sites", tags=["sites"])
Ctx = Depends(get_current_active_user_with_org)


def get_site(db: Session, ctx: CurrentUserContext, site_id: UUID) -> Site:
    site = db.get(Site, site_id)
    if site is None or site.organization_id != ctx.organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Site not found")
    return site


def check_agents(db: Session, ctx: CurrentUserContext, data: SiteIn) -> None:
    """Assigned agents must exist in the caller's organization."""
    wanted = {a for a in data.agent_assignments.values() if a}
    if not wanted:
        return
    found = {
        row.id for row in db.query(Agent.id).filter(Agent.organization_id == ctx.organization_id, Agent.id.in_(wanted))
    }
    if missing := wanted - found:
        raise HTTPException(422, f"Unknown agent: {', '.join(map(str, missing))}")


def check_claim_matching(db: Session, ctx: CurrentUserContext, data: SiteIn) -> None:
    """A credential chosen for embeddings must be the organization's OpenAI or Gemini configuration."""
    if data.claim_matching in ("auto", "keywords"):
        return
    credential = db.get(Credential, UUID(data.claim_matching))
    if credential is None or credential.organization_id != ctx.organization_id or credential.type not in PROVIDERS:
        raise HTTPException(422, "Claim matching needs one of this organization's OpenAI or Gemini configurations")


def apply(site: Site, data: SiteIn) -> None:
    """Copy settings onto the row; help centers keep their ids when sent back."""
    fields = data.model_dump(mode="json", exclude={"help_centers"})
    for key, value in fields.items():
        setattr(site, key, value)
    existing = {hc.id: hc for hc in site.help_centers}
    centers = []
    for position, hc in enumerate(data.help_centers):
        row = existing.get(hc.id) or HelpCenter()
        row.name, row.url, row.language, row.is_primary = hc.name, hc.url, hc.language, hc.is_primary
        row.position = position
        centers.append(row)
    site.help_centers = centers


def latest_runs(db: Session, organization_id: UUID, completed: bool = False) -> dict[UUID, AuditRun]:
    """Each site's highest-numbered run (only completed ones, if asked)."""
    query = db.query(AuditRun.site_id, func.max(AuditRun.number).label("number")).filter(
        AuditRun.organization_id == organization_id
    )
    if completed:  # full audits: an issue hunt has no score for the Sites list
        query = query.filter(AuditRun.status == "completed", AuditRun.mode == "full")
    latest = query.group_by(AuditRun.site_id).subquery()
    rows = db.query(AuditRun).join(
        latest, (AuditRun.site_id == latest.c.site_id) & (AuditRun.number == latest.c.number)
    )
    return {r.site_id: r for r in rows}


@router.get("", response_model=list[SiteListItem])
def list_sites(ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)):
    sites = (
        db.query(Site)
        .options(selectinload(Site.help_centers))
        .filter(Site.organization_id == ctx.organization_id)
        .order_by(Site.name)
        .all()
    )
    runs = latest_runs(db, ctx.organization_id)
    completed = latest_runs(db, ctx.organization_id, completed=True)

    def summary(run):
        return RunSummary.model_validate(run) if run else None

    return [
        SiteListItem(
            **SiteSummary.model_validate(site).model_dump(),
            last_run=summary(runs.get(site.id)),
            last_completed=summary(completed.get(site.id)),
        )
        for site in sites
    ]


@router.get("/defaults")
def defaults(ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)) -> dict:
    """A new site's settings (a SiteIn, not yet valid): everything on, each
    analysis on the agent seeded for it, if that agent still exists."""
    setup = db.get(OrgSetup, ctx.organization_id)
    seeded = {k: UUID(v) for k, v in (setup.seeded_agents if setup else {}).items()}
    live = {row.id for row in db.query(Agent.id).filter(Agent.organization_id == ctx.organization_id)}
    assignments = {k: v for k, v in seeded.items() if v in live and k in AGENT_ANALYSES}
    draft = SiteIn.model_construct(name="", start_url="", help_centers=[], agent_assignments=assignments)
    return draft.model_dump(mode="json")


@router.post("/detect", response_model=dict)
async def detect(body: DetectRequest, ctx: CurrentUserContext = Ctx):
    """Sitemap, sections and hreflang languages for a start URL (nothing is saved)."""
    return asdict(await discovery.detect(body.start_url, body.sitemap_url, body.respect_robots))


@router.post("", response_model=SiteOut, status_code=status.HTTP_201_CREATED)
def create_site(data: SiteIn, ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)):
    check_agents(db, ctx, data)
    check_claim_matching(db, ctx, data)
    site = Site(organization_id=ctx.organization_id, created_by=ctx.user.email)
    apply(site, data)
    db.add(site)
    db.commit()
    db.refresh(site)
    return site


@router.get("/{site_id}", response_model=SiteOut)
def read_site(site_id: UUID, ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)):
    return get_site(db, ctx, site_id)


@router.put("/{site_id}", response_model=SiteOut)
def update_site(site_id: UUID, data: SiteIn, ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)):
    site = get_site(db, ctx, site_id)
    check_agents(db, ctx, data)
    check_claim_matching(db, ctx, data)
    apply(site, data)
    db.commit()
    db.refresh(site)
    return site


@router.delete("/{site_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_site(site_id: UUID, ctx: CurrentUserContext = Ctx, db: Session = Depends(get_db)):
    db.delete(get_site(db, ctx, site_id))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
