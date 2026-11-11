# HOP Audit: agent notes

Built on [hop-core](https://github.com/Heretto/hop-core), pinned at **v0.1.20**
(`backend/requirements.txt` and the `@heretto/hop-ui` tarball in
`frontend/package.json`). Product spec and build order: `CLAUDE.md` and
`design/HANDOFF.md`; progress: `TODO.md`; where the last session left
off and what's open: `HANDOFF-NOTES.md`.

## Before changing anything

Run `./dev.sh check`. It runs lint, type checks, both test suites, the
production build and `hop-doctor --strict`, which is the definition of done.

## hop-core references: a different repository, not loaded here

- Integration rules, failure modes, upgrade steps: hop-core `AGENTS.md`
- Design system, components, tokens, app skeleton: hop-core `DESIGN-SYSTEM.md`

Read those instead of inferring from this project's code. Do not copy them here.

## What is specific to this project

- **Layout**: `backend/` (FastAPI on `create_hop_app`, run from that
  directory: modules import as `models`, `routes`, `settings`) and
  `frontend/` (Angular 22, zoneless, Vitest via `ng test`).
- **Settings**: one `.env` at the repo root for local runs and compose.
  `./dev.sh setup` creates it from `.env.example` with generated secrets and
  never overwrites it. `ENCRYPTION_KEY` cannot be rotated.
- **Start**: `./dev.sh` (free ports, generated proxy config, backend with
  `--reload`). `docker compose up --build` serves on :8080.
- **Deployment**: the shared HOP VM (`deploy/shared-vm/README.md`) layers
  `deploy/shared-vm/docker-compose.override.yml` on `docker-compose.yml`:
  Caddy terminates TLS and reaches `hop-audit-web` (nginx, port 8080) as
  `hop-audit` on the external `edge` network; nothing is published. Service
  names are prefixed (`hop-audit-web`, `hop-audit-backend`) because the web
  container shares `edge` with other apps; nginx reaches the backend by its
  prefixed name. The app is plain HTTP and never redirects to HTTPS; nginx
  and uvicorn (`--proxy-headers`) trust forwarded headers from private
  ranges. Compose derives the public-URL settings from `PUBLIC_URL` and
  sets `COOKIE_SECURE`; `GET /health` on the web container proxies
  `/api/health`. Keep one uvicorn worker (audits run in-process).
- **Schema**: new NOT NULL columns need a `server_default` so existing
  databases upgrade. Alembic in `backend/migrations`, run in-process at startup
  *before* hop-core's `create_all` (`backend/migrate.py`), so our tables are
  always versioned. Add a model to `backend/models/` and import it in
  `models/__init__.py`, then
  `./dev.sh alembic revision --autogenerate -m "..."` (with a scratch
  `DATABASE_URL` that is already at head). `tests/test_app.py` fails if models and
  migrations disagree.
- **Routes**: our routers live in `backend/routes/` and are mounted under
  `/api/v1`. Collections have no trailing slash, matching hop-core's own
  routes (`/api/v1/agents`); `/api/health` is public and outside the prefix.
- **Agents**: the six analysis agents are ordinary hop-core agents, seeded
  once per organization by `POST /api/v1/setup` (the shell calls it on load;
  `org_setup` records it so deleted agents stay deleted). Their context files
  are `backend/agent_context/<slug>/*.md`, mostly from the audit-asset-maker
  skill in `_reference/`. Model keys are hop-core credentials (Claude, OpenAI,
  Gemini, registered in `backend/main.py`).
- **Discovery** (`backend/discovery.py`): sitemap, sections and hreflang for
  a start URL, reused by the crawler. It sends an honest user agent and
  reports 401/403/429 and robots.txt refusals as `blocked`; never add retries
  with another agent. In this sandbox every outbound site returns 403 from the
  egress proxy, so live detection reads as blocked here.
- **Runs** (`backend/runner.py`): each audit is an asyncio task in this
  process with a pause/resume/cancel `Control`. Pause and resume are
  checked between pages and model requests; cancel also cancels the job's
  task (`Control.task`), so it stops a paused run, a page in progress or a
  retry wait at once, and the crawl gives pages in progress 5 s to stop
  (`STOP_GRACE`; Chromium tabs 5 s to close). The control routes are async,
  on the job's event loop, and cancel answers once the run has stopped
  (up to 10 s). A task cancelled without `Control.cancel` (the server
  shutting down) isn't recorded as cancelled. The run log
  (`RunLogEntry`) has a `detail` level for one step of many: each page
  the crawler visits (status, size, time, rendered, reused, links found),
  each answered agent request (findings, tokens, time) and each external
  link target that failed. Recorder.log doesn't commit detail entries; they
  ride on the next commit. `GET /runs/{id}/log?after=<id>` returns newer
  entries only and the audit page appends them; `run-log.ts` groups the
  log by stage in collapsible sections, steps behind a per-section
  toggle (the last 1,000 shown). The deliverables build log leaves detail
  out. Active runs left by a
  restart are marked failed at startup. `crawler.plan()` reads sitemaps per
  host and checks each help center's root; `Crawler` fetches, reuses
  unchanged pages from the last completed run (sitemap `lastmod`, then
  content hash) and follows links within help centers. With the site's
  Render JavaScript rule (`render_js`), `render.py` starts one Chromium
  per run (up to 2 tabs, closed before the analyses); the crawler still
  fetches each page itself, then Chromium is handed that response for the
  URL (`route.fulfill`), runs the page's scripts and returns the DOM. A
  page that fails to render, or a server without Chromium, is read as
  served and logged. It waits for the text to stop changing, not for the
  network to go quiet (Salesforce help centers never do), and launches
  Chromium with `--disable-dev-shm-usage` (render.CHROMIUM_ARGS, also used
  for PDFs). Reuse skips pages last stored as JavaScript shells.
  Paths, sections and
  include/exclude globs are relative to each help center's root
  (`backend/scope.py`), so `/de/authoring/x` is in section `/authoring`.
  Sections start below leading segments that aren't sections, found per help
  center from its sitemap paths (`scope.detect_prefix`): a language code when
  most pages sit under one (`/en/ccms/x` is in `/ccms`, as on Heretto portals),
  or one base folder every page shares with folders below it (`/docs/a/x` is
  in `/a`). Pages found by following links use the same prefix; a language
  code not in the sitemap is still skipped. The run log names the prefix.
  The crawler follows every link on a page (`PageContent.follow`, not
  stored), navigation and footers included, since sites without a sitemap
  are only reachable through them; the link check still reads main-content
  links only. A page that is a sign-in wall served as HTTP 200
  (`asks_sign_in`: under 80 words with a password field or wording like
  "requires authentication") is reported, not read: stored with no content
  and the error "Asks visitors to sign in", never followed; a help center
  whose first 5 pages are all refusals or sign-in pages is blocked, as
  for refusals.
  Refusals name the bot protection behind them when its headers say so
  (`discovery.protection`: Cloudflare's challenge `cf-mitigated:
  challenge` or firewall, DataDome, Akamai, Imperva, AWS WAF), in site
  detection, the crawl and the link check, and tell the user the site's
  owner can allow HOP Audit's user agent. Challenges are never solved or
  dodged: no browser user agent, and Render JavaScript only renders pages
  the crawler's own request already got.
  A site's crawl rule `source` is `crawl` (default) or `zendesk`:
  `backend/zendesk.py` reads each help center's published articles from
  Zendesk's Help Center API (`/api/v2/help_center/<locale>/…`), the
  locale from the help center's `/hc/<locale>` URL or its language. Same
  user agent, robots.txt, delay, include/exclude, scope, page limit and
  reuse (by edit date); refusals are reported. `crawler.plan_zendesk`
  plans the articles as targets that carry their article, so the crawler
  reads them without fetching the page; each becomes a page (title, body,
  category and section as breadcrumb, category as section, content
  `source: "zendesk"`). No link following or Chromium. SEO checks skip
  these pages (no page metadata). `discovery.detect` probes for the API on
  every start URL, so a site whose pages are refused can still offer it;
  the site form offers "Read through Zendesk's API" when it's found.
  Pages keep the extraction (`backend/extract.py`), not raw HTML. Besides
  `text` (what the analyses read) it keeps `blocks`, the main content's
  shape in reading order (headings, paragraphs, list items with depth,
  table rows, code, quotes, summaries, image and media markers), which
  the page screen's Crawled text tab draws (`crawled-text.ts`). Blocks are
  outside the checksum, so adding them changed no page's identity; pages
  crawled before them show the plain text with a note.
- **Analyses** (`backend/analysis.py`): readability (`readability.py`, a
  Flesch formula per language, none for ja/zh/ko…), SEO (`seo.py`) and links
  (`links.py`, external results cached a week per organization) run on the
  stored pages, so `POST /runs/{id}/analyze` can redo them without a crawl.
  Scores and run metrics are in `scoring.py`; the dashboard footnote states
  the same scoring rules, so change both together.
- **Checksum** (`extract.checksum`, stored as `Page.content_hash`): SHA-256
  of every extraction field the analyses read. A page whose checksum matches
  the last completed audit's (`Page.reused_from_id` set) keeps that audit's
  readability metrics, SEO checks and Readability Reviewer / SEO Analyst
  findings: nothing is recomputed and no tokens are spent. Only
  `run.force_reevaluate` (the Run audit toggle "Re-evaluate unchanged
  pages") evaluates them again. Links always run; content integrity reuses
  by its own rules (below).
  Add a field to `CHECKSUM_FIELDS` when an analysis starts reading it.
- **Agent review** (`backend/review.py`): the Readability Reviewer and SEO
  Analyst review one page per request, `AGENT_CONCURRENCY` at a time, with
  the site's and the run's focus. Each agent is built from its hop-core row
  and AI configuration the way hop-core's chat route does. Replies must be a
  JSON array (asked again once); a reply that runs out of `max_tokens`
  (reasoning models think inside it) is asked again with double the budget
  up to 65,536 (`REPLY_BUDGET`); quotes not found on the page are removed;
  429/5xx, timeouts and dropped connections (`httpx.TransportError`, which
  hop-core doesn't wrap in `AiProviderError`) are retried, then that page
  is skipped; three failed requests in a row stop the agent and fail its
  stage. `review.py` raises hop-core's `providers.GENERATION_TIMEOUT_SECONDS`
  from 120 s to 600 s: replies aren't streamed, and a large reply budget
  takes longer than 120 s. Anything that still escapes fails the run with
  its type and host (`runner.failure`) and a traceback in the server log. With no usable agent the stage keeps HOP Audit's metrics
  and says why. Dismissing a finding appends to the agent's feedback memory
  in hop-core's `### heading` format. Tests register a fake provider in
  `AiProviderRegistry` (see `tests/test_review.py`).
- **Links have no agent.** `links.py` checks every target (HTTP, redirects,
  fragment ids) and `propose_fix` writes the fix (relink, anchor, restore,
  remove) from the crawl. Organizations seeded before this keep a Link
  Validator agent that nothing uses; it can be deleted.
- **Content integrity** (`backend/integrity.py`) runs three passes, one
  request each, 4 at a time: (1) each article for issues inside it plus its
  checkable claims (`Page.integrity`; claims not on the page are dropped);
  (2) each (original, translation) pair (`Page.integrity_pair`, kept while
  both checksums match); (3) claims grouped by subject within a help center
  (`claims.py`), only groups whose statements differ, verdicts cached per
  site in `ClaimGroupReview` by group key. Grouping uses embeddings
  (`embeddings.py`, calling OpenAI `text-embedding-3-small` or Gemini
  `gemini-embedding-001` directly with the org's API key; hop-core has no
  embeddings) or keywords; `Site.claim_matching` is auto | keywords | a
  credential id, and keywords is also the fallback when embedding fails.
  A run may choose its own categories (`AuditRun.integrity_categories`; null
  means the site's). Unchanged articles, pairs and groups are reused unless
  forced, and only when their stored `categories` cover this run's (answers
  stored without them count as asked for the site's categories). Duplicate
  titles, links into another language's help center, broken links and
  missing translations are found in code. Quotes must be on their page or
  the finding goes to review. Codes are stable per site: a candidate
  sharing a category and a quote with the previous run's finding keeps its
  code and, if that triage was confirmed, its tier. Integrity counts show
  anywhere only once `run.triage.status == "confirmed"`; any change reopens
  it. Re-analysis never re-runs the integrity review over an existing
  triage.
- **Issue hunts** (`AuditRun.mode == "hunt"`, `backend/hunt.py`,
  `backend/sampling.py`): a run that looks for the most serious, provable
  problems instead of measuring every page. Config in `AuditRun.hunt.config`
  (`schemas.run.HuntIn`: `clusters` budget, default 50; `pages` crawl |
  sample; `sample_size`; optional `stop_after_high`). Analyses are forced to
  content integrity; scope is the whole site or sections. Stages: discover,
  [sample], crawl, survey, `content_integrity` (labelled "Review top
  clusters", so the agent card and log section work as in a full audit).
  Sample mode: the Content Integrity Reviewer reads the site map from
  discovery (sections, sizes, example paths or Zendesk titles) and picks up
  to 12 sections (`sampling.TASK`); without an agent or a usable answer,
  sections are ranked by stakes words and size; pages are taken round-robin,
  spread across each section, with their other-language versions; links are
  not followed. A site with no sitemap sections follows links up to the
  sample size instead. The survey uses no model (embeddings only for topics,
  as `claim_matching` allows): facts (numbers with units or currencies,
  normalized to one base) keyed by the three content words before them,
  inbound links, dated promises and risky-instruction regexes. Clusters:
  `values` (one fact, different values, different pages), `similar` (topic
  groups; identical copies skipped), `translation` (numbers differ), `stale`,
  `risky`; score = likelihood × stakes (1.5 when STAKES words match) × reach
  (inbound links, pages, languages); one cluster per page set. The top ones
  get one request each, 4 at a time; replies carry `same_scope`, and a firm
  comparison with `same_scope: false` goes to review. A firm High or Medium
  finding queues one follow-up (up to 10, outside the budget) with the
  cluster's related pages (other pages stating the fact, translations); a
  follow-up candidate quoting more pages replaces the one it followed.
  Candidates go through `integrity.verify`, `merge`, `assign` (stable codes;
  a hunt resolves nothing) into Findings and triage as usual. Hunts have no
  score: `last_completed`, `comparable_run` and the Sites list's last
  completed run skip them, and `/runs/{id}/analyze` refuses them.
  `run.hunt.clusters` (budget + 25 next in line, plus follow-ups) is saved
  after every cluster, so the audit page shows progress live.
- **Report and PDFs** (`report.py`, `report_export.py`, `pdf.py`): the
  full findings report is built from the tiers as they stand, confirmed or
  not (firm counted, review listed, drop left out; the page notes an
  unconfirmed triage, the exported document doesn't), in the skill's
  section order, as one table model (columns, rows of cells, each
  cell a list of runs: text, quote, slug, note, sev, code, br) that the
  page, the Jinja print template (`templates/report.html`) and the Word
  export all render. Letter PDFs come from Chromium through Playwright, as
  the skill renders them; the browser is installed apart from the package
  (`./dev.sh` tries `playwright install chromium`; the Dockerfile does it)
  and a missing browser answers 503 with how to install it. Brand assets
  (`assets/`) are embedded as data URIs by `rendering.asset`.
- **Deliverables** (`deliverables.py`, `routes/deliverables.py`): prospect
  reviews where content integrity has run; the triage needn't be confirmed
  (the checklist flags it until it is). A one-sheet's numbers (stats,
  categories, severity, issue mix, three examples: the triage's picks,
  then the most severe confirmed issues so the section is never empty,
  the lead sheet's second page (the next `MORE` confirmed issues, most
  severe first, each with its quotes as page one shows them (both sides
  of a contradiction) and links to its pages; left
  out when there are none),
  eyebrow, review sentences, footnote) are computed from the triage each
  time it's rendered; only the copy (headlines, subhead opening, executive
  lead sentence, why-it-matters lines, impact cards) comes from the
  Collateral Writer and is edited by people. One `Deliverables` row per run
  keeps the copy, the counts it was written against (a mismatch shows on
  the checklist), the heights the page measured, and the two hand-off
  ticks. The templates are the skill's, unchanged (`templates/onesheet_*`);
  their hex colors are the approved print design, and the lead's second
  page is ours in the same style. Each page is a top-level `div` of the
  sheet. The page shows each sheet in a sandboxed `srcdoc` frame
  (`SheetFrame`, every page, links open in a new tab) and measures each
  page's natural height the skill's way, keeping the tallest; the PDF
  route measures again in Chromium and refuses an overflow (409).
  A build runs in the background (`deliverables.start_build`, `spawn`):
  the row carries its status (idle | building | failed), error and a step
  log that also goes to the server log; the page polls every 2 s while it
  runs. Startup marks interrupted builds failed, and one stuck over 15
  minutes reads as failed. Tests replace `deliverables.spawn` to await
  the job.
  In the UI the page is called **Reports** (route still
  `/audits/:runId/deliverables`): the dashboard's Reports button opens it
  for every site, and every site gets every report: the one-sheets,
  internal note, copy, checklist and full findings report. A site's
  purpose (own | prospect) is only a label on Sites (user: "All the
  reports should be available for every site"). The run log is reached from Audit History (a row action).
- **Routes in the UI**: `/audits/:runId` is the dashboard (active runs
  redirect to `/audits/:runId/progress`), pages are
  `/audits/:runId/pages/:pageId`, triage is `/audits/:runId/findings`, the claims the integrity reviewer took
  from articles (and how pass 3 grouped them, `AuditRun.claim_groups`) are
  `/audits/:runId/claims`,
  `/sites/:id` opens the latest dashboard, and `/sites/:site/history` is the
  site's Audit history (there is no cross-site audit list; the sidebar has
  no Audits item and `/audits?site=` redirects there, `/audits` to Sites).
- **Timestamps**: use `models.types.UTCDateTime`, not `DateTime`. SQLite
  drops offsets, and naive values compare and serialize as local time.
- **Frontend tests** run Vitest in worker threads (`frontend/vitest.config.mts`,
  wired via `runnerConfig`). If `ng test` ends with "Worker exited
  unexpectedly … during stopping state" and no summary, a test probably
  failed and its report was lost: run again and read the full output.
- **Platform-specific installs**: the checkout may be shared between a Mac
  and a Linux container. Each platform has its own venv
  (`backend/.venv-<os>-<cpu>`); `frontend/node_modules` swaps its native
  packages (`npm install --no-save --os --cpu`, under a second) when the
  platform changes, falling back to a clean install. On the shared folder a
  stale entry can leave `node_modules` undeletable from the sandbox; dev.sh
  then moves it to `frontend/.node_modules-stale-*`, which the Mac side can
  delete. Both reinstall when their requirements or lockfile change.
- **UI**: hop-ui components and tokens only. Shared page patterns from the
  mockups (header, subtitle, empty state) are in
  `frontend/src/app/shared/_page.scss`. The top-bar mark
  (`frontend/public/hop-audit-mark.svg`) is the mockup's navy tile with the
  Material Symbols `fact_check` glyph. The sign-in page is hop-core's
  `HopLoginComponent` (redesigned in 0.1.20), branded through
  `HOP_LOGIN_CONFIG` and `HOP_LOGO_SRC` in `app.config.ts` (`LOGIN`,
  `LOGO_SRC`, which the shell's top bar shares); its background is
  hop-core's default (`--hop-login-bg` unset). `provideHopUi()` makes form
  fields outlined.
- **Single replica**: the scheduler (milestone 9) will run in-process.

## Upgrading hop-core

Resolve the current release (hop-core `AGENTS.md`, Step 0), bump the Python
requirement and the `@heretto/hop-ui` asset URL **together**, regenerate the
npm lock, rebuild, then re-run `./dev.sh check`.
