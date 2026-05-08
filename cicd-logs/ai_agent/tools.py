import logging
import os
import re
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

logger = logging.getLogger(__name__)

OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "kgpt-reasoning-text")

_LLM: Optional[ChatOpenAI] = None


def _get_llm() -> Optional[ChatOpenAI]:
    global _LLM
    if _LLM is not None:
        return _LLM

    if not OPENAI_API_KEY:
        logger.warning("LLM disabled for tools: OPENAI_API_KEY is not set")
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
        logger.exception("Failed to initialize tool LLM client; disabling tool LLM")
        return None


def _fallback_summary(text: str) -> str:
    if not text or not text.strip():
        return "No content available."
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    rx = re.compile(r"\b(traceback|exception|error|fatal|failed)\b", re.IGNORECASE)
    hits: list[str] = []
    for ln in lines:
        if rx.search(ln):
            hits.append(ln)
        if len(hits) >= 8:
            break
    if hits:
        return "Key lines:\n" + "\n".join(hits)
    return "\n".join(lines[:10])


@tool
def error_analysis_tool(summaries: list[str]) -> dict:
    """Analyze summaries to produce concise error summary and category."""
    combined = "\n".join([s for s in summaries if isinstance(s, str) and s.strip()])
    try:
        llm = _get_llm()
        if llm is None:
            raise RuntimeError("LLM disabled/unavailable")

        summary_messages = [
            SystemMessage(content="You are a DevOps Engineer."),
            HumanMessage(content=f"Provide a concise error summary:\n\n{combined}"),
        ]
        summary_resp = llm.invoke(summary_messages).content

        category_messages = [
            SystemMessage(content="You are a DevOps Engineer."),
            HumanMessage(
                content=(
                    "Categorize the issue into one of: Infrastructure, Git, Developer, Others. "
                    f"Provide only the category name.\n\n{combined}"
                )
            ),
        ]
        category_resp = llm.invoke(category_messages).content

        return {"summary": summary_resp, "category": category_resp}
    except Exception as exc:
        logger.warning("error_analysis_tool failed; returning fallback: %s", exc)
        return {"summary": _fallback_summary(combined), "category": "Others"}


@tool
def solution_tool(summaries: list[str]) -> str:
    """Generate a step-by-step solution with code if applicable."""
    combined = "\n".join([s for s in summaries if isinstance(s, str) and s.strip()])
    try:
        llm = _get_llm()
        if llm is None:
            raise RuntimeError("LLM disabled/unavailable")

        messages = [
            SystemMessage(content="You are an expert DevOps Engineer."),
            HumanMessage(
                content=(
                    "Analyze the provided log summary and provide a precise solution.\n\n"
                    "Format:\n"
                    "Steps: [step-by-step instructions]\n"
                    "Code: [required code changes or commands]\n\n"
                    f"Only one solution at a time.\n{combined}"
                )
            ),
        ]
        response = llm.invoke(messages)
        return response.content
    except Exception as exc:
        logger.warning("solution_tool failed; returning fallback: %s", exc)
        return (
            "Steps:\n"
            "1) Review the first failing error line in the job logs.\n"
            "2) Validate credentials/URLs/env vars used by the job.\n"
            "3) Re-run the pipeline after applying the fix.\n\n"
            "Code:\n"
            "Manual review required (LLM unavailable)."
        )
