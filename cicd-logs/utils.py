import json
import logging
from typing import Dict, Any
from ticketing import fetch_ticket_metadata
from ai_agent.agent import analyze_summaries
from dotenv import load_dotenv


from ticketing import raise_kap_ticket

from database import (
    execute_query,
    execute_one,
    execute_query_fetchall,
)

from llm_handler import (
    fetch_and_split_logs,
    summarize_chunks
)

logger = logging.getLogger(__name__)
load_dotenv()


def _default_ticket_priority(classification: str | None) -> str:
    if not classification:
        return "Medium"
    c = classification.strip().lower()
    if c in {"execution environment", "source control", "build"}:
        return "High"
    if c in {"configuration", "reporting", "parsing", "cleanup"}:
        return "Medium"
    return "Medium"


def _coalesce_nonempty(*vals: Any) -> str | None:
    for v in vals:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _build_ticket_description(
    *,
    summary: str | None,
    solution: str | None,
    job_url: str | None,
    pipeline_url: str | None,
    agent_ticket_description: str | None,
) -> str:
    if agent_ticket_description and agent_ticket_description.strip():
        return agent_ticket_description.strip()

    parts: list[str] = ["Pipeline/Job failure detected."]
    if pipeline_url:
        parts.append(f"Pipeline URL: {pipeline_url}")
    if job_url:
        parts.append(f"Job URL: {job_url}")
    if summary:
        parts.append("\nSummary:\n" + summary.strip())
    if solution:
        parts.append("\nRecommended fix:\n" + solution.strip())
    return "\n".join(parts).strip()


def get_response(blueprint, endpoint):
    """Load OpenAPI response examples."""
    return_obj = {}
    with open('api_responses.json', encoding='utf-8') as doc_json:
        if blueprint:
            resp_dict = json.load(doc_json)[blueprint][endpoint]
        else:
            return {"error": f"Endpoint '{endpoint}' not found"}

        for key, val in resp_dict.items():
            desc = val if isinstance(val, str) else json.dumps(val, indent=2)
            return_obj[int(key)] = {"description": desc.replace(' ', '&nbsp;')}

    return return_obj


def normalize_repo_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return url.rstrip("/")


def get_pipeline_db_id(pipeline_id):
    """Fetch internal tbl_pipelinesummaries.id by external pipeline_id."""
    row = execute_one(
        "SELECT id FROM tbl_pipelinesummaries WHERE pipeline_id = %s",
        (pipeline_id,)
    )
    return row[0] if row else None


def get_katapult_module_id_for_pipeline(pipeline_id):
    """Get katapult_module_id from linked tbl_config via pipeline_id."""
    row = execute_one(
        """
        SELECT c.katapult_module_id
        FROM tbl_pipelinesummaries p
        LEFT JOIN tbl_config c ON p.tbl_config_id = c.id
        WHERE p.pipeline_id = %s
        """,
        (pipeline_id,)
    )
    return row[0] if row and row[0] is not None else None


def resolve_config_id(repo_url, branch):
    """
    Resolve tbl_config.id for a given repo_url + branch based on tbl_config.
    If multiple matches found, prefer exact branch match; otherwise pick the smallest id.
    """
    normalized = normalize_repo_url(repo_url)

    rows = execute_query_fetchall("""
        SELECT id, development_branch, repo_url
        FROM tbl_config
    """)

    matching = [
        (cfg_id, dev_branch)
        for cfg_id, dev_branch, db_url in rows
        if normalize_repo_url(db_url) == normalized
    ]

    if not matching:
        return None

    if len(matching) == 1:
        return matching[0][0]

    branch_match = [cfg_id for cfg_id, dev_branch in matching if dev_branch == branch]
    if branch_match:
        return min(branch_match)

    return min(cfg_id for cfg_id, _ in matching)


def compute_pipeline_status(tbl_pipeline_id):
    """
    Compute pipeline status based on jobs for a given tbl_pipeline_id.
    Returns one of: 'failed', 'success', 'running', 'unknown'
    """
    if not tbl_pipeline_id:
        return "unknown"

    result = execute_one(
        """
        SELECT
            CASE
              WHEN SUM(CASE WHEN job_status = 'failed' THEN 1 ELSE 0 END) > 0 THEN 'failed'
              WHEN COUNT(*) > 0 AND SUM(CASE WHEN job_status = 'success' THEN 1 ELSE 0 END) = COUNT(*) THEN 'success'
              WHEN COUNT(*) = 0 THEN 'unknown'
              ELSE 'running'
            END AS pipeline_status
        FROM tbl_jobsummaries
        WHERE tbl_pipeline_id = %s
        """,
        (tbl_pipeline_id,)
    )

    return result[0] if result and result[0] is not None else "unknown"


def fill_job_db(data):
    """
    Insert or update job summary in tbl_jobsummaries using new schema.
    Requires that tbl_pipelinesummaries row for the given pipeline_id already exists.
    """
    tbl_pipeline_id = get_pipeline_db_id(data['pipeline_id'])
    if not tbl_pipeline_id:
        # logger.warning(
        #     "Pipeline summary not found for pipeline_id=%s; ensure fill_pipeline_db ran first.",
        #     data['pipeline_id']
        # )
        return

    # Optional: get katapult_module_id from linked config for convenience
    katapult_module_id = get_katapult_module_id_for_pipeline(data['pipeline_id'])

    execute_query(
        """
        INSERT INTO tbl_jobsummaries (
            time,
            tbl_pipeline_id,
            job_id,
            project_id,
            job_name,
            job_url,
            error_summary,
            classification,
            ai_solution,
            manual_solution,
            ticket_id,
            ticket_url,
            ticket_subject,
            ticket_description,
            ticket_priority,
            job_status,
            retriggered,
            katapult_module_id
        )
        VALUES (
            CURRENT_TIMESTAMP,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s
        )
        ON CONFLICT (tbl_pipeline_id, job_id)
        DO UPDATE SET
            time = CURRENT_TIMESTAMP,
            job_name = EXCLUDED.job_name,
            job_url = EXCLUDED.job_url,
            error_summary = EXCLUDED.error_summary,
            classification = EXCLUDED.classification,
            ai_solution = EXCLUDED.ai_solution,
            manual_solution = EXCLUDED.manual_solution,
            ticket_id = EXCLUDED.ticket_id,
            ticket_url = EXCLUDED.ticket_url,
            ticket_subject = EXCLUDED.ticket_subject,
            ticket_description = EXCLUDED.ticket_description,
            ticket_priority = EXCLUDED.ticket_priority,
            job_status = EXCLUDED.job_status,
            retriggered = EXCLUDED.retriggered,
            katapult_module_id = EXCLUDED.katapult_module_id;
        """,
        (
            tbl_pipeline_id,
            data['job_id'],
            data['project_id'],
            data.get('job_name'),
            data.get('job_url'),
            data.get('error_summary'),
            data.get('classification'),
            data.get('ai_solution'),
            data.get('manual_solution'),
            data.get('ticket_id'),
            data.get('ticket_url'),
            data.get('ticket_subject'),
            data.get('ticket_description'),
            data.get('ticket_priority'),
            data.get('job_status'),
            data.get('retriggered', 0),
            katapult_module_id
        )
    )

    logger.debug(
        "Job stored: pipeline_id=%s (tbl_pipeline_id=%s) job_id=%s",
        data['pipeline_id'], tbl_pipeline_id, data['job_id']
    )



def fill_pipeline_db(pipeline_id, pipeline_url, repo_url, branch, force_status=None):
    """
    force_status: Optionally override and set to success/failed/running

    """
    tbl_config_id = resolve_config_id(repo_url, branch)
    if not tbl_config_id:
        logger.warning("No matching tbl_config for repo=%s branch=%s", repo_url, branch)
        return

    # Compute status only if the caller did not provide an explicit one
    tbl_pipeline_id = get_pipeline_db_id(pipeline_id)
    pipeline_status = force_status if force_status else compute_pipeline_status(tbl_pipeline_id)

    execute_query(
        """
        INSERT INTO tbl_pipelinesummaries (
            time,
            pipeline_id,
            pipeline_url,
            pipeline_status,
            retriggered,
            tbl_config_id,
            branch
        )
        VALUES (
            CURRENT_TIMESTAMP,
            %s,
            %s,
            %s,
            COALESCE((SELECT retriggered FROM tbl_pipelinesummaries WHERE pipeline_id = %s), 0),
            %s,
            %s
        )
        ON CONFLICT (pipeline_id)
        DO UPDATE SET
            time= CURRENT_TIMESTAMP,
            pipeline_url= EXCLUDED.pipeline_url,
            pipeline_status= EXCLUDED.pipeline_status,
            tbl_config_id= EXCLUDED.tbl_config_id,
            branch= EXCLUDED.branch
        """,
        (
            pipeline_id,
            pipeline_url,
            pipeline_status,
            pipeline_id,
            tbl_config_id,
            branch
            # ticket_id,
            # ticket_url,
        )
    )
    # Refresh the internal id for logging (unchanged)
    tbl_pipeline_id = get_pipeline_db_id(pipeline_id)

    logger.debug(
        "Pipeline updated: pipeline_id=%s tbl_pipeline_id=%s status=%s branch=%s",
        pipeline_id, tbl_pipeline_id, pipeline_status, branch)


def increase_retry_count(pipeline_id):
    row = execute_one(
        "SELECT retriggered FROM tbl_pipelinesummaries WHERE pipeline_id = %s",
        (pipeline_id,)
    )

    if not row:
        logger.warning("Pipeline not found for retry increment: pipeline_id=%s", pipeline_id)
        return 0

    current = row[0] or 0

    if current >= 2:
        logger.info("Retry limit reached (2) for pipeline_id=%s", pipeline_id)
        return 2

    new_val = current + 1

    execute_query(
        """
        UPDATE tbl_pipelinesummaries
        SET retriggered = %s
        WHERE pipeline_id = %s
        """,
        (new_val, pipeline_id)
    )

    logger.info("Retry count updated: pipeline_id=%s retriggered=%s", pipeline_id, new_val)
    return new_val


def process_pipeline_data(project_id, job_id, pipeline_id, project_name, pipeline_url, build, project_web_url, branch):
    """
    Process pipeline job data with AI agent analysis.
    """
    try:
        chunks = fetch_and_split_logs(project_id, job_id)
        summaries = summarize_chunks(chunks)
        logger.info(f"Generated {len(summaries)} summaries for job {job_id}")

        job_url = f"{project_web_url}/-/jobs/{build['id']}"
        context = {
            "gitlab_project_id": project_id,
            "pipeline_id": pipeline_id,
            "pipeline_url": pipeline_url,
            "job_id": build["id"],
            "job_name": build.get("name"),
            "job_url": job_url,
            "branch": branch,
        }

        final_output = analyze_summaries(summaries, context=context)

        ticket_subject = _coalesce_nonempty(
            final_output.get("ticket_subject"),
            f"GitLab job failed: {build.get('name') or build['id']} (pipeline {pipeline_id})",
        ) or f"GitLab job failed: {build.get('name') or build['id']}"
        ticket_priority = _coalesce_nonempty(
            final_output.get("ticket_priority"),
            _default_ticket_priority(final_output.get("category")),
        ) or "Medium"
        ticket_description = _build_ticket_description(
            summary=final_output.get("summary"),
            solution=final_output.get("solution"),
            job_url=job_url,
            pipeline_url=pipeline_url,
            agent_ticket_description=final_output.get("ticket_description"),
        )
        ticket_info = fetch_ticket_metadata(pipeline_id)

        ticket_meta = raise_kap_ticket(
            gitlab_project_id=project_id,
            job_id=build["id"],
            job_url=job_url,
            subject=ticket_subject,
            description=ticket_description,
            priority=ticket_priority,
            or_code=ticket_info["or_code"],
            module_name=ticket_info["module_name"],
        ) or {}

        job_data = {
            'project_id': project_id,
            'job_id': build['id'],
            'pipeline_id': pipeline_id,
            'job_name': build.get('name'),
            'job_url': job_url,
            'error_summary': final_output['summary'],
            'classification': final_output['category'],
            'ai_solution': final_output['solution'],
            'manual_solution': None,
            'ticket_id': ticket_meta.get("ticket_id"),
            'ticket_url': ticket_meta.get("ticket_url"),
            'ticket_subject': ticket_subject,
            'ticket_description': ticket_description,
            'ticket_priority': ticket_priority,
            'job_status': build['status'],
            'retriggered': 0
        }
        
        logger.info(f"Agent classified job {job_id} as: {job_data['classification']}")
        
        fill_job_db(job_data)
        fill_pipeline_db(
            pipeline_id,
            pipeline_url,
            project_web_url,
            branch
        )
        
        logger.info(f"Successfully processed job {job_id} with AI analysis")
        
        return job_data
        
    except json.JSONDecodeError as e:
        logger.error("Agent JSON parse failed for job %s: %s", job_id, e)
        job_url = f"{project_web_url}/-/jobs/{build['id']}"
        ticket_subject = f"GitLab job failed: {build.get('name') or build['id']} (pipeline {pipeline_id})"
        ticket_description = _build_ticket_description(
            summary="AI analysis failed - check raw logs",
            solution="Manual review required",
            job_url=job_url,
            pipeline_url=pipeline_url,
            agent_ticket_description=None,
        )
        ticket_priority = "Medium"
        ticket_meta = raise_kap_ticket(
            gitlab_project_id=project_id,
            job_id=build["id"],
            job_url=job_url,
            subject=ticket_subject,
            description=ticket_description,
            priority=ticket_priority,
        ) or {}
        fallback_data = {
            'project_id': project_id,
            'job_id': build['id'],
            'pipeline_id': pipeline_id,
            'job_name': build.get('name'),
            'job_url': job_url,
            'error_summary': "AI analysis failed - check raw logs",
            'classification': "Miscellaneous",
            'ai_solution': "Manual review required",
            'manual_solution': None,
            'ticket_id': ticket_meta.get("ticket_id"),
            'ticket_url': ticket_meta.get("ticket_url"),
            'ticket_subject': ticket_subject,
            'ticket_description': ticket_description,
            'ticket_priority': ticket_priority,
            'job_status': build['status'],
            'retriggered': 0
        }
        fill_job_db(fallback_data)
        fill_pipeline_db(
            pipeline_id,
            pipeline_url,
            project_web_url,
            branch,
            # ticket_id=ticket_meta.get("ticket_id"),
            # ticket_url=ticket_meta.get("ticket_url"),
        )
        return fallback_data
        
    except Exception as e:
        logger.error("Pipeline processing failed for job %s: %s", job_id, e)
        raise
       

def test_agent_pipeline():
    """Test the full pipeline with dummy data."""
    test_summaries = [
        "Database connection timeout after 30s",
        "Port 8080 already in use by another process",
        "Git authentication failed: invalid credentials"
    ]
   
    result = analyze_summaries(test_summaries)
    logger.info("Test Agent Output: %s", json.dumps(result, indent=2))
   
    return result

def handle_success_pipeline(data):
    pipeline_id = data['object_attributes']['id']
    project_id = data['project']['id']
    pipeline_url = f"{data['project']['web_url']}/-/pipelines/{pipeline_id}"
    project_web_url = data['project']['web_url']
    branch = data['object_attributes']['ref']

    builds = get_allowed_stage_jobs(data.get('builds', []))
    # Insert jobs as before
    for build in builds:
        fill_job_db({
            'pipeline_id': pipeline_id,
            'job_id': build['id'],
            'project_id': project_id,
            'job_name': build.get('name'),
            'job_url': f"{project_web_url}/-/jobs/{build['id']}",
            'job_status': build['status'],
            'error_summary': None,
            'classification': None,
            'ai_solution': None,
            'manual_solution': None,
            'retriggered': 0
        })

    pipeline_status = compute_status_from_allowed_stage_jobs(builds)
    fill_pipeline_db(pipeline_id, pipeline_url, project_web_url, branch, force_status=pipeline_status)

def handle_failed_pipeline(data):
    pipeline_id = data['object_attributes']['id']
    project_id = data['project']['id']
    pipeline_url = f"{data['project']['web_url']}/-/pipelines/{pipeline_id}"
    project_web_url = data['project']['web_url']
    branch = data['object_attributes']['ref']

    # Use retry counter from DB instead of hardcoding
    # retry_count = increase_retry_count(pipeline_id)
    retry_count = 0

    builds = get_allowed_stage_jobs(data.get('builds', []))
    if retry_count < 2:
        for build in builds:
            if build['status'] == "failed":
                process_pipeline_data(
                    project_id,
                    build['id'],
                    pipeline_id,
                    data['project']['name'],
                    pipeline_url,
                    build,
                    project_web_url,
                    branch
                )
            else:
                fill_job_db({
                    'pipeline_id': pipeline_id,
                    'job_id': build['id'],
                    'project_id': project_id,
                    'job_name': build.get('name'),
                    'job_url': f"{project_web_url}/-/jobs/{build['id']}",
                    'job_status': build['status'],
                    'error_summary': None,
                    'classification': None,
                    'ai_solution': None,
                    'manual_solution': None,
                    # 'retriggered': retry_count,
                    'retriggered': 0
                })

    pipeline_status = compute_status_from_allowed_stage_jobs(builds)
    fill_pipeline_db(pipeline_id, pipeline_url, project_web_url, branch, force_status=pipeline_status)


ALLOWED_STAGES = {"KATAPULT", "POSTBUILD", "GITUPDATE", "KATAPULT_COVERAGE_PROCESSING", "build_klocwork", "klockwork", "klocwork", "KLOCWORK_REPORT"}

def compute_status_from_allowed_stage_jobs(builds):
    """
    builds: list of job dicts from ALLOWED_STAGES only
    Returns: 'success', 'failed', 'running', or 'unknown'
    """
    if not builds:
        return "unknown"
    # Ignore manual jobs completely
    effective_builds = [
        b for b in builds
        if b.get("status") not in {"manual"}
    ]
    if not effective_builds:
        # Only manual jobs exist → pipeline is success
        return "success"

    statuses = {b["status"] for b in effective_builds}

    if "failed" in statuses:
        return "failed"
    elif statuses <= {"success"}:
        return "success"
    else:
        # any running, pending, etc: treat as running
        return "running"


def get_allowed_stage_jobs(builds):
    """
    Return only builds where stage matches required stages.
    """
    return [b for b in builds if b.get("stage") in ALLOWED_STAGES]


def webhook(data):
    """Webhook entrypoint adapted to new DB structure, with stage filtering."""
    try:
        status = data['object_attributes']['status']
        pipeline_id = data['object_attributes']['id']
        project_id = data['project']['id']
        pipeline_url = f"{data['project']['web_url']}/-/pipelines/{pipeline_id}"
        branch = data['object_attributes']['ref']
        repo_url = data['project']['web_url']
        builds = data.get("builds", [])
       
        filtered_builds = get_allowed_stage_jobs(builds)
        if not filtered_builds:
            logger.info(
                f"Pipeline {pipeline_id} ignored; no jobs for allowed stages ({ALLOWED_STAGES})."
            )
            return  # Nothing to do

        # Create/Update pipeline summary (if needed) so jobs can reference it.
        fill_pipeline_db(pipeline_id, pipeline_url, repo_url, branch)

        # Process only with filtered builds (patch the data sent to handler)
        data["builds"] = filtered_builds

        if status == "success":
            handle_success_pipeline(data)
        else:
            handle_failed_pipeline(data)

        # logger.info("Webhook processed (allowed stages only)")

    except Exception as e:
        logger.exception("Webhook error: %s", e)



