# CI/CD Logs Webhook Monitor + AI Ticketing (GitLab)

This service receives **GitLab pipeline webhooks**, fetches failing job logs, summarizes them with an **LLM**, stores results in **Postgres**, and optionally raises a **KAP/Redmine ticket** with the AI-generated summary + recommended fix.

## What you get

- FastAPI endpoint to receive GitLab webhooks (`POST /webhook`)
- Stage filtering (only process selected job stages)
- GitLab job log fetch + chunking + summarization (`llm_handler.py`)
- AI root-cause classification + suggested solution (`ai_agent/`)
- Postgres persistence for pipeline/job summaries (`database.py`, `utils.py`, `SQL_REPO_DB.sql`)
- Optional ticket creation in KAP/Redmine (`ticketing.py`)
- Redis + RQ worker support for async processing (`worker.py`, `tasks.py`)
- RQ dashboard mounted at `/rq` (in the API container)

## High-level flow

1. GitLab sends a pipeline webhook to `POST /webhook`.
2. The API passes the payload to `tasks.process_event(...)`.
3. `utils.webhook(...)`:
   - filters jobs by `ALLOWED_STAGES`
   - upserts pipeline summary in DB
   - for failed jobs: fetches GitLab job logs, summarizes chunks, asks the AI agent for root-cause + solution, and (optionally) raises a ticket
   - upserts job summary + pipeline summary updates in DB

For a detailed walkthrough, see `CODE_OVERVIEW.md`.

## Run locally (dev)

### 1) Prerequisites

- Python 3.10+
- Redis
- Postgres (schema from `SQL_REPO_DB.sql`)

### 2) Install dependencies

```bash
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 3) Configure environment variables

Create a local `.env` (do not commit secrets). These are the most important variables (see **Configuration** below for the full list):

- Redis: `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `RQ_QUEUE`
- Postgres: `DBHOST`, `DBPORT`, `DB_NAME`, `DB_USER`, `PASSWORD`
- GitLab logs: `GITLAB_TOKEN`
- LLM: `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`
- Ticketing (optional): `KAP_URL`, `KAP_API_KEY`, `KAP_PROJECT_ID`, `KAP_ISSUE_TRACKER_ID`

### 4) Start the API

```bash
uvicorn main:app --host 0.0.0.0 --port 5000 --reload
```

### 5) (Optional) Start an RQ worker

The current `main.py` calls `process_event(data)` directly (synchronous). If you enable queueing (see `main.py`), start a worker:

```bash
python worker.py
```

### 6) Smoke test

- `GET /health` → checks Redis connectivity
- `POST /webhook` → send a GitLab pipeline webhook payload
- `GET /rq` → RQ dashboard (best used in Docker, because it points to `redis:6379`)

## Run with Docker Compose

`docker-compose.yml` brings up:

- `redis` (Redis 7)
- `api` (FastAPI/Gunicorn image)
- `worker` (RQ worker image, scaled)
- `dashboard` (rq-dashboard UI on port `9181`)

By default in `docker-compose.yml`:

- API is published on `http://localhost:5005`
- RQ dashboard container is published on `http://localhost:9181`

Typical usage:

```bash
docker compose up --build
```

## Deploy with Kubernetes (kustomize)

This repo includes basic manifests in `k8s/` for:

- `cicd-logs-api` (FastAPI/Gunicorn)
- `cicd-logs-worker` (RQ worker replicas)
- `redis` (simple in-cluster Redis for dev/test)

### 1) Create image pull secret (for `kdpr01.kpit.com`)

```bash
kubectl -n cicd-logs create secret docker-registry kdpr-regcred \
  --docker-server=kdpr01.kpit.com \
  --docker-username="$KDPR_USERNAME" \
  --docker-password="$KDPR_PASSWORD" \
  --docker-email="devnull@example.com"
```

### 2) Create app secrets

Use `k8s/secret.example.yaml` as a template (do not commit real secrets):

```bash
kubectl apply -f k8s/namespace.yaml
kubectl -n cicd-logs apply -f k8s/secret.example.yaml
```

### 3) Apply manifests

```bash
kubectl apply -k k8s/
```

### 4) Verify

```bash
kubectl -n cicd-logs get pods
kubectl -n cicd-logs logs -f deploy/cicd-logs-api
kubectl -n cicd-logs logs -f deploy/cicd-logs-worker
kubectl -n cicd-logs port-forward svc/cicd-logs-api 5000:80
```

Then open:

- `GET http://localhost:5000/live`
- `GET http://localhost:5000/ready`
- `GET http://localhost:5000/health` (Redis connectivity)

## GitLab webhook setup

Configure a **Pipeline events** webhook in GitLab pointing to:

- `POST http(s)://<host>:5000/webhook`

This service expects a payload that includes (at minimum):

- `object_attributes.id` (pipeline id)
- `object_attributes.status` (`success` / `failed` / …)
- `object_attributes.ref` (branch)
- `project.id`, `project.web_url`, `project.name`
- `builds[]` entries with `id`, `name`, `status`, `stage`

For failed jobs, the service fetches job logs via GitLab API, so `GITLAB_TOKEN` must have permission to read job traces for that project.

## Database setup

Create the tables using:

- `SQL_REPO_DB.sql`

The code expects these main tables:

- `tbl_projects`
- `tbl_config`
- `tbl_pipelinesummaries`
- `tbl_jobsummaries`

Notes:

- DB connections are pooled via `database.init_db_pool()` (called from the FastAPI lifespan).
- `utils.fill_pipeline_db()` links a pipeline to `tbl_config` via `(repo_url, branch)` matching.

## Configuration (env vars)

### API / Redis / RQ

- `APP_PORT` (default `5000`)
- `REDIS_HOST` (default `localhost`)
- `REDIS_PORT` (default `6379`)
- `REDIS_DB` (default `0`)
- `REDIS_CONNECT_TIMEOUT` (default `3`)
- `REDIS_SOCKET_TIMEOUT` (default `5`)
- `REDIS_URL` (optional; used for `/rq` dashboard mount)
- `RQ_QUEUE` (default `cicd_queue`)
- `JOB_TTL_SECONDS` (used by dedupe/queueing logic if enabled)

### Logging

- `LOG_LEVEL` (default `INFO`)
- `LOG_FORMAT` (`json` or `text`, default `json`)
- `SERVICE_NAME` (optional; included in JSON logs if set)
- `LOG_TO_FILE` (default `false`)
- `LOG_FILE_PATH` (default `webhook.log` when `LOG_TO_FILE=true`)

### Postgres

- `DBHOST`
- `DBPORT`
- `DB_NAME`
- `DB_USER`
- `PASSWORD`
- `DB_STRICT` (default `false`; if true, fail fast on DB init)
- `DB_RETRY_INTERVAL_SECONDS` (default `10`; cooldown between DB re-init attempts)

### GitLab (log fetch)

- `GITLAB_TOKEN` (used as `PRIVATE-TOKEN` header)
- `GITLAB_BASE_URL` (default `https://gitlab.kpit.com`)
- `GITLAB_TIMEOUT_SECONDS` (default `60`)

### LLM / AI analysis

- `OPENAI_BASE_URL`
- `OPENAI_API_KEY`
- `OPENAI_MODEL` (default `kgpt-reasoning-text` in `ai_agent/agent.py`)

### Ticketing (KAP/Redmine) — optional

If these are not set, ticket creation is disabled and processing continues.

- `KAP_URL`
- `KAP_API_KEY`
- `KAP_PROJECT_ID`
- `KAP_ISSUE_TRACKER_ID` (must be set; code comment says support tracker is `3`)
- `KAP_ASSIGNED_TO_ID` (optional)
- `KAP_VERIFY_SSL` (default `true`)
- `KAP_TIMEOUT_SECONDS` (default `15`)
- Priority mapping (optional): `KAP_PRIORITY_LOW_ID`, `KAP_PRIORITY_MEDIUM_ID`, `KAP_PRIORITY_HIGH_ID`, `KAP_PRIORITY_CRITICAL_ID`

## Logs / observability

- Application logs are written to stdout (JSON by default) via `logger.py` (recommended for Grafana/Loki scraping).
- Optional file logging can be enabled via env vars (see **Logging** below).
- RQ dashboard:
  - API-mounted dashboard: `GET /rq` (uses `redis:6379`)
  - Separate dashboard container (Compose): `http://localhost:9181`

## Repo map

- `main.py` — FastAPI app + endpoints
- `tasks.py` — worker task wrapper that calls `utils.webhook`
- `worker.py` — RQ worker process
- `utils.py` — main webhook processing logic (DB + AI + ticketing)
- `llm_handler.py` — GitLab log fetch + chunk summarization
- `ai_agent/` — agent prompt + agent invocation
- `ticketing.py` — KAP/Redmine ticket creation + metadata fetch
- `database.py` — Postgres connection pool + query helpers
- `SQL_REPO_DB.sql` — DB schema
- `docker-compose.yml`, `Dockerfile`, `worker_dockerfile` — deployment
- `.gitlab-ci.yml` — CI build/push images
