# LeadBeast

**Single-operator, self-hosted B2B lead-ops platform.** Finds, scores, triages, drafts outreach for, and tracks local-business opportunities. Built for solo operators selling marketing/web/SEO/automation services to SMBs. Not multi-tenant SaaS.

Live demo: https://leadbeastroar-production.up.railway.app (private — needs operator token)

---

## Table of contents

1. [Stack](#stack)
2. [Architecture](#architecture)
3. [Quick start — local](#quick-start--local)
4. [Environment variables](#environment-variables)
5. [Deployment](#deployment)
   - [Railway (recommended, proven)](#railway-recommended-proven)
   - [Fly.io](#flyio)
   - [Render](#render)
   - [VPS with Docker Compose](#vps-with-docker-compose)
   - [AWS ECS Fargate](#aws-ecs-fargate)
   - [Google Cloud Run](#google-cloud-run)
   - [Not suitable: Vercel, Netlify, Cloudflare Workers](#not-suitable-vercel-netlify-cloudflare-workers)
6. [CLI reference](#cli-reference)
7. [Operating the pipeline](#operating-the-pipeline)
8. [Tests and development](#tests-and-development)
9. [Project status](#project-status)

---

## Stack

- **Python 3.12** (strict 3.12, not 3.13+)
- **FastAPI** + **Uvicorn** — HTTP app
- **Jinja2** + **HTMX** + Leaflet.js — UI (no React, no SPA)
- **PostgreSQL 16** — single datastore (app data + queue + outbox)
- **Procrastinate** — DB-as-queue, no Redis
- **SQLAlchemy 2** + **Alembic** — ORM + migrations
- **Pydantic v2** + **pydantic-settings** — config
- **structlog** — JSON logging
- **Typer** — CLI (`lb` command)
- **WeasyPrint** — PDF reports
- **httpx** + **tenacity** — HTTP client with retries
- **Docker** — containers (app, worker, postgres)

## Architecture

**Modular monolith** with Protocol-based adapters at every external edge: data source, contact enrichment, CRM, channel, model, report generator.

**10-stage pipeline:**
```
Collect → Resolve → Vitality → Detect → Audit → Score → Contact → Draft → Approve → Send
```
Every stage is idempotent by `(business_id, campaign_id, stage, run_id)`. Append-only `evidence_event` (DB-level `REVOKE UPDATE, DELETE`). Immutable `score_snapshot`. Pure `fold()` reduces evidence → current state.

**Two processes:**
- `app` — FastAPI serving `/ui/*` and `/api/v1/*` (starts with `uvicorn leadbeast.app:app`)
- `worker` — Procrastinate consumer executing deferred jobs (starts with `python -m leadbeast.pipeline.worker`)

Both talk to the same Postgres. The worker auto-applies Procrastinate schema on first boot.

---

## Quick start — local

**Requirements:** Python 3.12, PostgreSQL 16 running on `localhost:5432`.

```bash
# 1. Clone and create venv
git clone https://github.com/aghaazbutt/leadbeastroar.git
cd leadbeastroar
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 2. Create Postgres role and database
sudo -u postgres psql <<SQL
CREATE ROLE leadbeast WITH LOGIN PASSWORD 'leadbeast_local_dev';
CREATE DATABASE leadbeast OWNER leadbeast;
SQL

# 3. Configure env
cp .env.example .env
# Edit .env — the defaults match the DB you just created.

# 4. Migrate + run
set -a && . .env && set +a
.venv/bin/alembic upgrade head
.venv/bin/uvicorn leadbeast.app:app --host 127.0.0.1 --port 8000

# 5. In another terminal, start the worker
set -a && . .env && set +a
.venv/bin/python -m leadbeast.pipeline.worker
```

Open http://127.0.0.1:8000/ui/login and paste the value of `LB_API_TOKEN` from `.env`.

**Docker Compose alternative:**
```bash
cp .env.example .env
docker compose up -d --build   # app, worker, postgres, caddy
docker compose logs -f app worker
```

---

## Environment variables

All variables load from `.env` (local) or the hosting platform's env store (prod). The app is permissive on missing values — unused adapters stay stubbed and the app boots. Required variables are marked with ⚠️.

### Core app

| Variable | Default | Purpose |
|---|---|---|
| `LB_ENV` | `dev` | `dev`, `staging`, or `prod` — enables demo seeding in `dev` only |
| `LB_SECRET_KEY` ⚠️ | `insecure-dev-key` | 32-byte hex, used for cookies/signing — generate with `python -c 'import secrets; print(secrets.token_hex(32))'` |
| `LB_API_TOKEN` ⚠️ | `operator-token-change-me` | The single-operator login token — paste into `/ui/login` or send as `Authorization: Bearer <token>` |
| `LB_OPERATOR_EMAIL` | `you@example.com` | Shown in reports and User-Agent strings |
| `LB_TIMEZONE` | `Asia/Karachi` | Operator timezone, affects report date formatting |
| `LB_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LB_DRY_RUN` | `true` | When `true`, Send stage logs instead of calling channel adapter |

### Database

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` ⚠️ | `postgresql+psycopg://leadbeast:...@postgres:5432/leadbeast` | Full SQLAlchemy URL; also accepts plain `postgresql://` (auto-rewritten to `+psycopg`) |
| `PROCRASTINATE_DSN` ⚠️ | same as DATABASE_URL but plain `postgresql://` | Procrastinate connector — same DB, different scheme |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_HOST`, `POSTGRES_PORT` | — | Only read by `docker-compose.yml` when composing a DSN; the app only reads `DATABASE_URL` |

### Cost guard (USD cents)

| Variable | Default | Purpose |
|---|---|---|
| `LB_CAP_PER_RUN` | `500` | Max spend per pipeline run, in cents |
| `LB_CAP_PER_DAY` | `2000` | Max spend per rolling 24h |
| `LB_CAP_PER_MONTH` | `30000` | Max spend per calendar month |

Each adapter emits `cost_cents_per_record`; the cost guard aborts before the cap is hit.

### Model provider — pick ONE

Set `LB_MODEL_PROVIDER` and fill in the matching key.

| Variable | Default | Purpose |
|---|---|---|
| `LB_MODEL_PROVIDER` | `ollama` | One of `null`, `ollama`, `anthropic`, `openai`, `groq`, `gemini`, `cerebras` |
| `OLLAMA_HOST` | `http://ollama:11434` | Only needed when `LB_MODEL_PROVIDER=ollama` |
| `OLLAMA_MODEL` | `llama3.1:8b` | Which pulled model to use |
| `ANTHROPIC_API_KEY` | — | Required when `LB_MODEL_PROVIDER=anthropic` |
| `ANTHROPIC_MODEL` | `claude-sonnet-4-6` | — |
| `GROQ_API_KEY` | — | Required when `LB_MODEL_PROVIDER=groq` — get it at https://console.groq.com |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | — |
| `GEMINI_API_KEY` | — | Required when `LB_MODEL_PROVIDER=gemini` — get it at https://aistudio.google.com/apikey |
| `GEMINI_MODEL` | `gemini-2.0-flash` | — |
| `CEREBRAS_API_KEY` | — | Required when `LB_MODEL_PROVIDER=cerebras` — get it at https://inference.cerebras.ai |
| `CEREBRAS_MODEL` | `llama3.3-70b` | — |

**Free tiers:** `groq` (30 req/min, Llama 3.3 70B, fastest), `gemini` (15 req/min, Flash), `cerebras` (fast Llama on CS-3). `null` is a deterministic stub that needs no key — fine for dev.

### Source adapters

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_PLACES_API_KEY` | — | Enables `lb ingest places` and the "Google Places" option in the map UI. Requires Google Cloud billing + "Places API" enabled. Legacy Nearby Search endpoint is used (New Places API needs a separate console toggle). |
| `OSM_USER_AGENT` | `leadbeast/0.1` | Required by OpenStreetMap Overpass API. Format: `name/version (email)` |

### Channel adapter — email outreach

| Variable | Default | Purpose |
|---|---|---|
| `LB_CHANNEL_PROVIDER` | `null` | One of `null` (log-only), `ses` (Amazon SES), `listmonk` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `SES_FROM_EMAIL` | — | Required for SES |
| `LISTMONK_URL`, `LISTMONK_USER`, `LISTMONK_PASSWORD` | — | Required for Listmonk |

### CRM adapter

| Variable | Default | Purpose |
|---|---|---|
| `LB_CRM_PROVIDER` | `null` | `null` (no CRM push) or `espo` (EspoCRM REST) |
| `ESPOCRM_URL`, `ESPOCRM_API_KEY` | — | Required for Espo |

### Dialer (Twilio)

| Variable | Default | Purpose |
|---|---|---|
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | — | Only used by the Dialer Board module |

### Map provider

| Variable | Default | Purpose |
|---|---|---|
| `LB_MAP_PROVIDER` | `none` | `none`, `mapbox`, or `google` — affects which tile layer the map UI uses. OSM tiles are the free default when `none`. |
| `MAPBOX_TOKEN` | — | Required for Mapbox tiles |
| `GOOGLE_MAPS_API_KEY` | — | Required for Google Maps tiles |

---

## Deployment

LeadBeast needs **two long-lived processes** (app + worker) and **one persistent Postgres**. That rules out serverless platforms. Options below are ranked by fit.

### Railway (recommended, proven)

This is what the live demo runs on. ~$20-30/month for app + worker + Postgres.

```bash
# 1. Install CLI and sign in
npm i -g @railway/cli
railway login

# 2. Create a project and the three services
railway init                                      # creates the project
railway add --database postgres                   # Postgres service
railway add --repo <you>/<repo> --service app     # app service (uses Dockerfile)
railway add --repo <you>/<repo> --service worker  # worker service

# 3. Point worker at the worker Dockerfile
railway variables --service worker --set "RAILWAY_DOCKERFILE_PATH=Dockerfile.worker"

# 4. Set shared env vars on BOTH services
for svc in app worker; do
  railway variables --service $svc \
    --set "DATABASE_URL=\${{Postgres.DATABASE_URL}}" \
    --set "PROCRASTINATE_DSN=\${{Postgres.DATABASE_URL}}" \
    --set "LB_ENV=prod" \
    --set "LB_SECRET_KEY=$(python -c 'import secrets; print(secrets.token_hex(32))')" \
    --set "LB_API_TOKEN=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
    --set "LB_OPERATOR_EMAIL=you@example.com" \
    --set "LB_LOG_LEVEL=INFO" \
    --set "LB_DRY_RUN=true" \
    --set "LB_MODEL_PROVIDER=groq" \
    --set "GROQ_API_KEY=your-key" \
    --set "GOOGLE_PLACES_API_KEY=your-key"
done

# 5. Expose the app
railway domain --service app
```

The Dockerfile's `CMD` already honours `$PORT`. The worker's `Dockerfile.worker` runs `python -m leadbeast.pipeline.worker`.

### Fly.io

```bash
fly launch --dockerfile Dockerfile --no-deploy  # creates fly.toml
fly postgres create                              # managed Postgres
fly postgres attach <pg-app> -a <your-app>       # sets DATABASE_URL
fly secrets set LB_SECRET_KEY=... LB_API_TOKEN=... GROQ_API_KEY=... GOOGLE_PLACES_API_KEY=... PROCRASTINATE_DSN=$(fly ssh console -C 'printenv DATABASE_URL')
fly deploy

# Worker as a second app (or process group)
fly launch --dockerfile Dockerfile.worker -a <your-app>-worker
fly secrets set --app <your-app>-worker <same vars>
fly deploy --app <your-app>-worker
```

### Render

Create three services from the dashboard:
- **Web Service** → Docker, repo root, uses `Dockerfile`
- **Background Worker** → Docker, repo root, Dockerfile path: `Dockerfile.worker`
- **PostgreSQL** → Internal name `postgres`

Set the same environment variables on both web and worker services.

### VPS with Docker Compose

Matches the spec's "docker compose up on one VPS" posture. Cheapest option — ~$5/month on Hetzner or DigitalOcean.

```bash
# On the VPS
git clone https://github.com/aghaazbutt/leadbeastroar.git /opt/leadbeast
cd /opt/leadbeast
cp .env.example .env
nano .env       # fill in keys

docker compose up -d --build

# Point your domain DNS at the VPS IP, then edit docker/Caddyfile:
# leadbeast.yourdomain.com {
#     reverse_proxy app:8000
# }
docker compose restart caddy
```

Caddy handles TLS automatically via Let's Encrypt.

### AWS ECS Fargate

1. Push both images to ECR:
   ```bash
   aws ecr create-repository --repository-name leadbeast-app
   aws ecr create-repository --repository-name leadbeast-worker
   docker build -t leadbeast-app .
   docker build -t leadbeast-worker -f Dockerfile.worker .
   # tag + push (aws ecr get-login-password … | docker login …)
   ```
2. Create an RDS Postgres 16 instance; put its hostname/credentials in Secrets Manager
3. Define two ECS task definitions (app, worker) pulling from ECR, both referencing the same RDS secret
4. Run the app task behind an Application Load Balancer; run the worker task as a long-lived service with `desiredCount=1`
5. Set env vars via the task definition — same list as Railway

### Google Cloud Run

Cloud Run works for the **app** (stateless HTTP) but **not** the worker (no long-lived background tasks on the free tier — the request-scoped timeout kills Procrastinate).

Option: run **app** on Cloud Run + **worker** on a small GCE VM (or Cloud Run Jobs triggered by Cloud Scheduler for periodic batches). Use Cloud SQL for Postgres.

### Not suitable: Vercel, Netlify, Cloudflare Workers

- **No long-lived worker** — Procrastinate needs a persistent process listening on the queue. Serverless function invocations end when the request ends.
- **No persistent DB connections** — serverless cold starts thrash the pool. Even with Neon/PlanetScale serverless drivers, Procrastinate's connector expects a stable session.
- **Hard 10-60s request timeouts** — the detect/score/draft pipeline can take minutes per batch.
- **No file system for WeasyPrint font cache** — PDF reports will be slow or fail.

If someone insists, you can deploy the FastAPI app on Vercel via `@vercel/python` and point it at a Neon/Supabase Postgres, but drafts and sends will never process because nothing runs the worker.

---

## CLI reference

```bash
# Packs (loaded on first run)
lb pack-seed

# Campaigns
lb campaign new "My Campaign" --pack-key visibility_gap

# Ingest — populate businesses table
lb ingest csv seeds/businesses.csv "My Campaign"
lb ingest osm "My Campaign" --lat 31.4702 --lon 74.4113 --radius-m 5000
lb ingest places "My Campaign" --lat 31.4702 --lon 74.4113 --radius-m 3000 --type dentist --max-pages 2

# Run the pipeline — detect, score, draft
lb run-pipeline "My Campaign" --limit 50

# Approve pending drafts (operator convenience)
lb approve "My Campaign" --n 10

# Quick DB counts
lb stats
```

All commands pick up `DATABASE_URL`, `LB_*`, and API keys from `.env`.

---

## Operating the pipeline

End-to-end flow for a new campaign:

1. **Create campaign** — UI `/ui/campaigns` or `lb campaign new "Lahore Dentists"`
2. **Ingest businesses** — on the map page, drop a pin, pick a campaign, click "Ingest at this pin" (OSM = free, Places = paid); or use the CLI
3. **Run the pipeline** — `lb run-pipeline "Lahore Dentists" --limit 50`
   - Detect: runs `https_present`, `website_reachable`, `business_hours_on_site` against each business's website
   - Score: applies the pack's scoring rubric against the evidence
   - Draft: generates an outreach email via the configured `LB_MODEL_PROVIDER`
4. **Approve drafts** — UI `/ui/approvals`, one-click approve/skip
5. **Send** — happens automatically after approval if `LB_CHANNEL_PROVIDER` is `ses` or `listmonk`. With `null`, send is logged only.
6. **Review** — `/ui/opportunities` for ranked list; `/ui/business/<id>` for evidence detail; `/ui/reports/<id>` for a WeasyPrint visibility report PDF.

---

## Tests and development

```bash
make test       # pytest
make lint       # ruff check
make fmt        # ruff format
make type       # mypy --strict on src/leadbeast
```

Critical invariants under test:
- `fold()` is pure and deterministic (property-tested with Hypothesis)
- `policy.check()` blocks sub-90% precision signals from reaching drafts
- `evidence_event` table rejects UPDATE/DELETE at the DB level
- `score_snapshot` rows are immutable

---

## Project status

**V1 core (shipped):**
- ✅ Schema, Alembic migrations, append-only evidence, immutable snapshots
- ✅ 10-stage pipeline wired (Collect → Send)
- ✅ 3 offline detectors: `https_present`, `website_reachable`, `business_hours_on_site`
- ✅ 3 source adapters: CSV, OpenStreetMap (Overpass), Google Places (legacy Nearby Search)
- ✅ 7 model adapters: null, ollama, anthropic, openai, groq, gemini, cerebras
- ✅ 3 channel adapters: null, SES, Listmonk
- ✅ 2 CRM adapters: null, EspoCRM
- ✅ WeasyPrint report adapter
- ✅ 11 UI pages (Opportunities, Business 360, Campaigns, Approvals, Map, Dialer, Reports, Conversations, Market, Sources, Panic Alerts)
- ✅ Cost guard with per-run/day/month caps
- ✅ Golden-set gate (`src/leadbeast/golden/gate.py`)
- ✅ Policy engine (`src/leadbeast/policy/check.py`)
- ✅ Procrastinate worker auto-applies schema on first boot

**Known gaps:**
- Only 3 detectors — spec implies more per pack (review count, GMB presence, SEO signals, page speed)
- `Vitality`, `Audit`, `Contact` stages absorbed into `Detect` — not explicit
- Panic Alerts crawler backend is not implemented (UI exists)
- Compliance (TCPA/GDPR/DNC/STIR-SHAKEN) not implemented
- ML scoring (propensity/embeddings) not implemented

**Spec files** (in repo root):
- `LeadBeast — Developer Specification (Python) (2).pdf` — authoritative stack
- `LeadBeast — Product Feature Document v3.6.pdf` — product scope (111 pages)
- `LeadBeast UI Design.pdf` — UI reference (12 pages)

---

## License

Private — not open source. All rights reserved.
