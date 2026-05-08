# Code Overview (Detailed)

This document explains how the code is organized and how a GitLab pipeline webhook turns into:

- stored DB records (pipeline/job summaries), and
- an optional KAP/Redmine support ticket (with AI summary + fix).

If you are new to the repo, start with `main.py` → `tasks.py` → `utils.py`.

---

## Architecture (at a glance)

**Entry:** GitLab → `POST /webhook` (FastAPI)  
**Async option:** API → Redis (RQ queue) → `worker.py` → `tasks.process_event`  
**Core logic:** `utils.webhook`  
**AI summarization:** `llm_handler.py` + `ai_agent/agent.py`  
**Ticketing:** `ticketing.raise_kap_ticket`  
**Persistence:** Postgres via `database.py` helpers

### Sequence (failed pipeline)

1. `main.webhook_response()` receives JSON payload.
2. `tasks.process_event(data)` calls `utils.webhook(data)`.
3. `utils.webhook(data)`:
   - extracts `pipeline_id`, `project_id`, `repo_url`, `branch`, `builds`
   - filters `builds` to `ALLOWED_STAGES`
   - upserts `tbl_pipelinesummaries` (so jobs can link to it)
4. If pipeline status is failed:
   - for each failed build job:
     1. fetch job logs from GitLab (`llm_handler.fetch_gitlab_logs`)
     2. split logs into chunks (`llm_handler.fetch_and_split_logs`)
     3. summarize each chunk (`llm_handler.summarize_chunks`)
     4. run agent over summaries + context (`ai_agent.agent.analyze_summaries`)
     5. build ticket subject/description + pick priority (`utils._build_ticket_description`, `_default_ticket_priority`)
     6. look up OR code + module name (DB) (`ticketing.fetch_ticket_metadata`)
     7. (optional) create KAP/Redmine ticket (`ticketing.raise_kap_ticket`)
     8. upsert job summary (`utils.fill_job_db`)
     9. update pipeline row with final status and ticket info (`utils.fill_pipeline_db`)

---

## Key modules and functions

### `main.py`

**Purpose:** FastAPI entrypoint for webhook + health endpoints, plus optional RQ queue integration.

Important parts:

- `lifespan(...)`: calls `database.init_db_pool()` once at startup.
- `POST /webhook` → `webhook_response(...)`:
  - reads JSON payload
  - currently calls `process_event(data)` directly (synchronous)
  - contains commented-out dedupe + `q.enqueue(...)` logic for Redis/RQ
- `GET /health`: checks Redis connection.
- `GET /queue-size`: returns current RQ queue length.
- mounts an RQ dashboard at `/rq` via `rq_dashboard_fast.RedisQueueDashboard`.

### `tasks.py`

**Purpose:** A thin wrapper that runs in both the API process and the worker process.

- `process_event(data, dedupe_key=None, job_timeout=None)`:
  - prints a start message and calls `utils.webhook(data)`
  - re-raises errors (so RQ can mark the job failed)

### `worker.py`

**Purpose:** Runs an RQ worker process.

- Connects to Redis using `REDIS_HOST/REDIS_PORT/REDIS_DB`.
- Listens to queue `RQ_QUEUE` (default `cicd_queue`).
- Starts `rq.Worker` and calls `worker.work()`.

### `utils.py` (core business logic)

This is the main “pipeline webhook handler” module.

#### Data shaping helpers

- `normalize_repo_url(url)`: strips `.git` and trailing `/` to normalize repository URLs.
- `_coalesce_nonempty(*vals)`: returns the first non-empty string.

#### DB lookup helpers

- `get_pipeline_db_id(pipeline_id)`: maps GitLab pipeline id → internal `tbl_pipelinesummaries.id`.
- `get_katapult_module_id_for_pipeline(pipeline_id)`: reads `katapult_module_id` via the pipeline’s `tbl_config` link.
- `resolve_config_id(repo_url, branch)`:
  - reads all `tbl_config` rows
  - matches by normalized `repo_url`
  - prefers exact `development_branch == branch` if multiple matches

#### DB write helpers (upserts)

- `fill_pipeline_db(pipeline_id, pipeline_url, repo_url, branch, force_status=None, ticket_id=None, ticket_url=None)`:
  - resolves `tbl_config_id`
  - computes pipeline status from job rows (unless `force_status` is provided)
  - upserts `tbl_pipelinesummaries` and stores branch + (optional) ticket info
- `fill_job_db(data)`:
  - requires pipeline row to exist first (so `tbl_pipeline_id` is available)
  - upserts `tbl_jobsummaries` keyed by `(tbl_pipeline_id, job_id)`

#### Pipeline/job status logic

- `ALLOWED_STAGES`: the only job stages that this service will process.
- `get_allowed_stage_jobs(builds)`: filters the webhook’s `builds` list using `ALLOWED_STAGES`.
- `compute_status_from_allowed_stage_jobs(builds)`:
  - ignores manual jobs
  - returns `success`, `failed`, `running`, or `unknown`
- `compute_pipeline_status(tbl_pipeline_id)`:
  - computes status using DB job rows (failed wins, then all-success, else running/unknown)

#### AI + ticket pipeline

- `process_pipeline_data(project_id, job_id, pipeline_id, project_name, pipeline_url, build, project_web_url, branch)`:
  - fetches + summarizes GitLab job logs
  - calls `ai_agent.agent.analyze_summaries(...)` with a context block
  - builds ticket subject/description/priority (prefers the agent’s suggested values when present)
  - fetches DB metadata for the ticket (OR code + module name)
  - calls `ticketing.raise_kap_ticket(...)` (optional)
  - persists the job and pipeline results to DB

#### Webhook entrypoint

- `webhook(data)`:
  - reads `data['object_attributes']['status']` and pipeline identifiers
  - filters to allowed stages
  - creates/updates the pipeline row
  - dispatches to:
    - `handle_success_pipeline(data)` → records successful jobs
    - `handle_failed_pipeline(data)` → for each failed job, calls `process_pipeline_data(...)`

### `llm_handler.py`

**Purpose:** Fetch GitLab job logs and summarize them chunk-by-chunk.

- `fetch_gitlab_logs(project_id, job_id)`:
  - calls GitLab API `GET /projects/:id/jobs/:job_id/trace`
  - uses `PRIVATE-TOKEN: $GITLAB_TOKEN`
- `fetch_and_split_logs(project_id, job_id)`:
  - uses `RecursiveCharacterTextSplitter` with:
    - `CHUNK_SIZE=4000`
    - `CHUNK_OVERLAP=200`
- `summarize_chunks(chunks)`:
  - runs `ChatOpenAI.invoke(...)` per chunk with a summarization prompt

### `ai_agent/agent.py`

**Purpose:** Convert chunk summaries into a single structured JSON output:

- `summary` (root-cause summary)
- `category` (one of the defined categories)
- `solution` (actionable steps)
- `ticket_subject`, `ticket_description`, `ticket_priority`

Key parts:

- A long `system_prompt` describing classification rules and the required JSON schema.
- `agent = create_agent(model=llm, tools=tools, system_prompt=system_prompt)`
- `analyze_summaries(summaries, context=None)`:
  - injects a “Context (do not invent values)” JSON block when context is provided
  - invokes the agent
  - parses JSON
  - normalizes categories and ensures non-empty defaults if parsing fails

### `ai_agent/tools.py`

**Purpose:** Tools used by the agent.

- `error_analysis_tool(summaries)` → returns `{summary, category}`
- `solution_tool(summaries)` → returns a solution string (steps + code/commands)

### `ticketing.py`

**Purpose:** Ticket integration (KAP/Redmine).

- `fetch_ticket_metadata(pipeline_id)`:
  - uses Postgres to find OR code + module name for a given pipeline
- `raise_kap_ticket(...)`:
  - posts to `POST $KAP_URL/issues.json` with `X-Redmine-API-Key`
  - supports:
    - `assigned_to_id`
    - `priority_id` mapping via `KAP_PRIORITY_*_ID`
    - custom fields (OR code, module name, job URL, support category)
  - if required env vars are missing, logs a warning and returns `None` (ticketing disabled)

### `database.py`

**Purpose:** Postgres connection pool + convenience query helpers.

- `init_db_pool(minconn=1, maxconn=10)` uses `psycopg2.pool.SimpleConnectionPool`
- `execute_query(...)`, `execute_one(...)`, `execute_query_fetchall(...)` are used throughout `utils.py` and `ticketing.py`

### `logger.py`

**Purpose:** Central logging setup.

- logs to stdout (JSON by default); optional file logging via env vars

---

## Database schema

Schema source: `SQL_REPO_DB.sql`

Main relationships:

- `tbl_projects` → `tbl_config` (project/module configuration)
- `tbl_config` → `tbl_pipelinesummaries` (which module config a pipeline belongs to)
- `tbl_pipelinesummaries` → `tbl_jobsummaries` (pipeline has many jobs)

The code depends on `tbl_config.repo_url` and `tbl_config.development_branch` to link a pipeline to a config row.

---

## Operational notes

- **Stage filtering:** Only jobs whose `stage` is in `utils.ALLOWED_STAGES` are processed.
- **Async vs sync:** `main.py` currently processes inline. To fully use Redis/RQ, enable enqueueing in `main.py` and run `worker.py`.
- **Dedupe:** There is a commented-out dedupe key in `main.py` (hash of object kind + project id + event id + status). If enabled, it uses Redis `SETNX` + TTL.

