import os
import logging
import re
from typing import Optional
import requests
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_text_splitters import RecursiveCharacterTextSplitter

load_dotenv()

logger = logging.getLogger(__name__)

GITLAB_TOKEN = os.getenv('GITLAB_TOKEN')
GITLAB_BASE_URL = (os.getenv("GITLAB_BASE_URL") or "https://gitlab.kpit.com").rstrip("/")
OPENAI_BASE_URL = os.getenv('OPENAI_BASE_URL')
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "kgpt-reasoning-text")

CHUNK_SIZE = 4000
CHUNK_OVERLAP = 200

_LLM: Optional[ChatOpenAI] = None


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid int for %s=%r; using default=%s", name, raw, default)
        return default


def _get_llm() -> Optional[ChatOpenAI]:
    global _LLM
    if _LLM is not None:
        return _LLM

    if not OPENAI_API_KEY:
        logger.warning("LLM disabled: OPENAI_API_KEY is not set")
        return None

    try:
        _LLM = ChatOpenAI(
            model=OPENAI_MODEL,
            base_url=OPENAI_BASE_URL,
            api_key=OPENAI_API_KEY,
            temperature=0,
        )
        return _LLM
    except Exception:
        logger.exception("Failed to initialize LLM client; disabling LLM summarization")
        return None


def _fallback_summary_from_text(text: str) -> str:
    """
    Best-effort summary without an LLM: extract a few high-signal error lines.
    """
    if not text or not text.strip():
        return "No log content available."

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "No log content available."

    patterns = [
        r"\b(traceback|exception|error|fatal|failed)\b",
        r"\b(exit code|returned non-zero)\b",
        r"\b(assertion failed)\b",
    ]
    rx = re.compile("|".join(patterns), re.IGNORECASE)
    hits: list[str] = []
    for ln in lines:
        if rx.search(ln):
            hits.append(ln)
        if len(hits) >= 10:
            break

    if hits:
        return "Key log lines:\n" + "\n".join(hits[:10])

    # Fallback: return head/tail hints
    head = "\n".join(lines[:5])
    tail = "\n".join(lines[-5:]) if len(lines) > 5 else ""
    if tail and tail != head:
        return "Log excerpt:\n" + head + "\n...\n" + tail
    return "Log excerpt:\n" + head

# Fetch logs from GitLab
def fetch_gitlab_logs(project_id: int, job_id: int) -> str:
    """Fetch CI/CD logs for a specific GitLab job."""
    if not GITLAB_TOKEN:
        msg = "GITLAB_TOKEN is not set; unable to fetch GitLab job trace."
        logger.warning("%s project_id=%s job_id=%s", msg, project_id, job_id)
        return msg

    headers = {"PRIVATE-TOKEN": GITLAB_TOKEN}
    timeout_s = _env_int("GITLAB_TIMEOUT_SECONDS", 60)
    url = f"{GITLAB_BASE_URL}/api/v4/projects/{project_id}/jobs/{job_id}/trace"

    try:
        response = requests.get(url, headers=headers, timeout=timeout_s)
        if response.status_code == 200:
            return response.text or ""

        # Preserve body snippet for debugging, but keep it small.
        snippet = (response.text or "").strip().replace("\n", " ")[:300]
        raise RuntimeError(f"Failed to fetch logs: HTTP {response.status_code} ({snippet})")
    except requests.RequestException as exc:
        logger.warning(
            "GitLab log fetch failed project_id=%s job_id=%s: %s",
            project_id,
            job_id,
            exc,
        )
        return f"GitLab log fetch failed: {exc}"


def fetch_and_split_logs(project_id: int, job_id: int) -> list[str]:
    """Fetch logs and split them into manageable chunks."""
    log_data = fetch_gitlab_logs(project_id, job_id)
    if not log_data or not log_data.strip():
        return ["No log data returned from GitLab."]
    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP
    )
    return text_splitter.split_text(log_data)

def summarize_chunk_with_langchain(chunk: str, llm: ChatOpenAI) -> str:
    """Summarize a single chunk using LangChain's ChatOpenAI wrapper."""
    messages = [
        SystemMessage(content="You are a DevOps Engineer."),
        HumanMessage(content=f"Summarize the following log snippet:\n\n{chunk}"),
    ]
    response = llm.invoke(messages)
    return response.content

def summarize_chunks(chunks: list[str]) -> list[str]:
    """Summarize each chunk using the LangChain ChatOpenAI model."""
    summaries = []
    llm = _get_llm()
    for i, chunk in enumerate(chunks):
        try:
            if llm is None:
                raise RuntimeError("LLM disabled/unavailable")
            logger.info("Summarizing chunk %s/%s", i + 1, len(chunks))
            summary = summarize_chunk_with_langchain(chunk, llm)
            summaries.append(summary)
        except Exception as exc:
            logger.warning("Chunk summarization failed (%s/%s): %s", i + 1, len(chunks), exc)
            summaries.append(_fallback_summary_from_text(chunk))
    return summaries

