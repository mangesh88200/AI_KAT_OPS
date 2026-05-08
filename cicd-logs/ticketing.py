import os
import logging
from typing import Any
from database import execute_one
import requests

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int | None = None) -> int | None:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    try:
        return int(val)
    except ValueError:
        logger.warning("Invalid int for %s=%r; ignoring", name, val)
        return default


def _priority_to_id(priority: str | None) -> int | None:
    if not priority:
        return None
    key = priority.strip().upper()
    return _env_int(f"KAP_PRIORITY_{key}_ID")


def fetch_ticket_metadata(pipeline_id):
    """
    Fetch OR Code, Module Name and other ticket metadata dynamically
    using pipeline_id.
    """
    try:
        row = execute_one(
            """
            SELECT
                p.or_code,
                c.module_name
            FROM tbl_pipelinesummaries ps
            JOIN tbl_config c ON ps.tbl_config_id = c.id
            JOIN tbl_projects p ON c.tbl_project_id = p.id
            WHERE ps.pipeline_id = %s
            """,
            (pipeline_id,),
        )
        if not row:
            return {"or_code": None, "module_name": None}
        return {"or_code": row[0], "module_name": row[1]}
    except Exception:
        logger.exception("Failed to fetch ticket metadata for pipeline_id=%s", pipeline_id)
        return {"or_code": None, "module_name": None}


def raise_kap_ticket(
    *,
    gitlab_project_id: int | None,
    job_id: int | None,
    job_url: str | None,
    subject: str,
    description: str,
    priority: str | None = None,
    or_code: str | None = None,
    module_name: str | None = None,

) -> dict[str, Any] | None:

    kap_url = (os.getenv("KAP_URL") or "").strip().rstrip("/")
    api_key = (os.getenv("KAP_API_KEY") or "").strip()
    project_id = _env_int("KAP_PROJECT_ID")
    tracker_id = _env_int("KAP_ISSUE_TRACKER_ID")   # MUST BE 3 FOR SUPPORT TRACKER

    if not kap_url or not api_key or not project_id or not tracker_id:
        logger.warning(
            "KAP ticketing disabled; missing one of KAP_URL/KAP_API_KEY/KAP_PROJECT_ID/KAP_ISSUE_TRACKER_ID"
        )
        return None

    assigned_to_id = _env_int("KAP_ASSIGNED_TO_ID")

    # Correct priority mapping
    priority_id = _priority_to_id(priority)

    timeout_s = _env_int("KAP_TIMEOUT_SECONDS", 15) or 15

    verify_ssl_raw = (os.getenv("KAP_VERIFY_SSL") or "true").strip().lower()
    verify_ssl = verify_ssl_raw not in {"0", "false", "no"}

    # Append job metadata
    extra_lines: list[str] = []
    if gitlab_project_id is not None:
        extra_lines.append(f"GitLab Project ID: {gitlab_project_id}")
    if job_id is not None:
        extra_lines.append(f"Job ID: {job_id}")
    if job_url:
        extra_lines.append(f"Job URL: {job_url}")
    if extra_lines:
        description = "\n".join(extra_lines) + "\n\n" + description

    # ----------------------------
    # FINAL FIXED PAYLOAD
    # ----------------------------

    payload: dict[str, Any] = {
        "issue": {
            "project_id": project_id,
            "tracker_id": tracker_id,
            "subject": subject.strip(),
            "description": description.strip(),
            "is_private": True,
            
            "custom_fields": [
                        {"id": 80, "value": or_code or ""},         # OR Code
                        {"id": 1279, "value": module_name or ""},   # Module Name
                        {"id": 1187, "value": job_url or ""},       # GitLab Job URL
                        {"id": 1360, "value": "8"}                  # Support Category
                    ]

        }
    }

    # Assigned to user if providedhttps://gitlab.kpit.com/optimizer-and-simulation-tool-ost/functa-katapult-build/functa-ui/-/jobs/12104432
    if assigned_to_id is not None:
        payload["issue"]["assigned_to_id"] = assigned_to_id

    # Priority if provided
    if priority_id is not None:
        payload["issue"]["priority_id"] = priority_id

    url = f"{kap_url}/issues.json"
    headers = {
        "X-Redmine-API-Key": api_key,
        "Content-Type": "application/json",
    }

    try:
        resp = None
        resp = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=timeout_s,
            verify=verify_ssl
        )
        if resp.status_code >= 400:
            body = (resp.text or "").strip().replace("\n", " ")[:500]
            logger.warning("KAP/Redmine error HTTP %s: %s", resp.status_code, body)

        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            logger.warning("KAP/Redmine returned non-JSON response: %r", (resp.text or "")[:500])
            return None
        issue = data.get("issue") if isinstance(data, dict) else None
        ticket_id = issue.get("id") if isinstance(issue, dict) else None
        if not ticket_id:
            logger.warning("KAP ticket created but id missing; response=%s", data)
            return None

        return {
            "ticket_id": ticket_id,
            "ticket_url": f"{kap_url}/issues/{ticket_id}"
        }

    except requests.RequestException as e:
        logger.warning("Failed to create KAP ticket (request error): %s", e)
        return None
    except Exception as e:
        logger.exception("Failed to create KAP ticket: %s", e)
        return None
    
