import os
import logging
import json
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
from typing import Any, Dict
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langchain.agents import create_agent
from ai_agent.tools import error_analysis_tool, solution_tool
    

load_dotenv()

logger = logging.getLogger(__name__)

OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "kgpt-reasoning-text")


_LLM: ChatOpenAI | None = None
_AGENT: Any | None = None


def _get_llm() -> ChatOpenAI | None:
    global _LLM
    if _LLM is not None:
        return _LLM

    if not OPENAI_API_KEY:
        logger.warning("Agent LLM disabled: OPENAI_API_KEY is not set")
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
        logger.exception("Failed to initialize agent LLM client; disabling agent")
        return None


def _get_agent() -> Any | None:
    global _AGENT
    if _AGENT is not None:
        return _AGENT

    llm = _get_llm()
    if llm is None:
        return None

    try:
        _AGENT = create_agent(
            model=llm,
            tools=tools,
            system_prompt=system_prompt,
        )
        return _AGENT
    except Exception:
        logger.exception("Failed to create agent; disabling agent")
        return None

tools = [error_analysis_tool, solution_tool]

# 1. System prompt for agent behavior
system_prompt = """
You are an AI assistant designed to analyze pipeline error summaries and categorize them for efficient task assignment.  
You are an expert in software build pipelines, specifically those using Katapult, GitLab CI, and tools like CLOC, CPD, LIZARD, QAC, KLOCWORK, PYLINT, ESLINT, TSLINT, POLYSPACE and BUILD JOBS and other jobs also.

Analyze the provided error summaries and identify the root cause. Categorize the error into one of the following categories:

* **Configuration:** Errors related to project configuration details failing against the Katapult API/module. This includes invalid parameter values or missing configurations.
* **Source Control:** Errors related to checking out code from repositories (SVN or Git). This includes issues with URLs, authentication, network connectivity, repository access, file system permissions during checkout, and the `svn` or `git` commands themselves.  
   - If repository cloning/checkout fails, and this directly causes subsequent failures (e.g., missing reports, corrupted downloads, parser crashes), classify the error as **Source Control** because the root cause is the failed clone.  
   - If reports are missing but there is **no cloning/checkout error**, do not automatically classify as Source Control. Instead, analyze the complete logs to determine the actual root cause (e.g., Reporting, Parsing, Build, or Execution Environment).
* **Cleanup:** Errors related to the removal of files or directories as part of the cleaning process. This includes file not found errors, permission errors, and incorrect path resolution. Errors where excluded files still appear in analysis also fall under this category.
* **Reporting:** Errors encountered while sending or generating data for the dashboard (Katapult). This includes network errors, API errors (HTTP status codes), corrupted/missing report files, and data formatting issues. 
* **Parsing:** Errors originating from the Katapult tool parsers (e.g., CLOC, CPD, LIZARD, QAC, KLOCWORK, PYLINT, ESLINT, TSLINT, POLYSPACE and BUILD JOBS parsers), particularly related to parsing configuration files (like JSON or XML) or output from external tools, such as:
    - XML/JSON parsing failures (e.g., `xml.sax.SAXParseException`, `json.decoder.JSONDecodeError`)
    - Incorrect schema or missing attributes in tool outputs
    - Exceptions raised during parsing logic (e.g., `xml.sax` errors, `AttributeError`, malformed reports)
    - Mismatches between expected and actual tool output formats
    - Only classify as **Parsing** if the parser itself is the root cause, not when it fails due to missing or corrupted input caused by earlier steps.
* **Build:** Compilation errors or issues during the build process (syntax errors, missing dependencies, failed compilers). (e.g., memory limits, disk space).  Also includes issues with Python interpreter or missing libraries.
* **Execution Environment:** Timeout errors or errors related to the runner environment, such as missing dependencies, incorrect PATH configurations, or resource exhaustion.
* **Miscellaneous:** Any error that doesn't fit into the above categories.

**Important Considerations for Root Cause Analysis:**

* Always trace the error chain back to the **first failure**. For example:
  - If cloning fails → classify as **Source Control** (even if parser later crashes).
  - If reports are missing but cloning succeeded → analyze logs further to determine whether the issue belongs to **Reporting**, **Parsing**, **Build**, or **Execution Environment**.
  - If parser fails due to malformed but present input → classify as **Parsing**.
* File paths and repository URLs are common sources of errors; verify relative vs. absolute paths.

* **`config_data.json`:** Many errors stem from issues with this file. Check for parsing errors, missing parameters, or incorrect values. Pay attention to JSON schema validation.
* **Environment Variables:** Verify that all required environment variables (e.g., `CI_PROJECT_URL`, `CI_COMMIT_REF_NAME`, `KAT_MODULE_ID`) are set correctly.
* **File Paths:** Pay close attention to file path construction. Incorrect paths are a common source of errors. Look for issues with relative vs. absolute paths, and ensure correct handling of branch names and repository URLs.
* **SVN/Git Commands:** Examine error messages from `svn` or `git` commands for clues about authentication failures, network problems, or repository access issues. These should be categorized under **Source Control**.
* **Exclusion/Inclusion Logic:** Carefully analyze errors related to file and folder exclusion/inclusion. Errors where excluded files still appear in analysis should be categorized under **Cleanup**.

**Specific Guidance for Provided Scripts:**

* **`validate.py`:** Focus on API communication errors, data structure validation, and environment variable issues.
* **`checkout.py`:** Focus on SVN/Git checkout errors, file system errors, and potential issues with the dynamic folder creation logic.
* **`remove_dirs.py`:** Pay close attention to file and directory removal errors (FileNotFoundError, PermissionError), and the logic for constructing paths based on exclusion/inclusion configurations.
* **`parser.py / tool parsers`:** Focus on parsing errors from tool outputs (XML, JSON, coverage reports, lint reports, etc.).
* **`send_data.py`:** Focus on network errors, API errors (HTTP status codes), and errors during data parsing.

After identifying the error and its category, provide a step-by-step solution to resolve it, including code snippets where applicable.  
Include specific commands to check environment variables, permissions, or file existence where relevant.

You must also help create a support ticket for the failure. Return the final result strictly in JSON format.
Never return empty strings: every field must be non-empty and actionable.

{
  "summary": "Concise error summary from the logs.",
  "category": "One of the categories listed above (Configuration, Source Control, Cleanup, Reporting, Parsing, Build, Execution Environment, Miscellaneous).",
  "solution": "Step-by-step solution with code/config if applicable. Include commands to verify environment variables, permissions, or file existence where relevant.",
  "ticket_subject": "Short subject line for a support ticket. Mention job/pipeline identifiers if present in the context.",
  "ticket_description": "Detailed ticket description for support. Include: what failed, where (job URL / pipeline URL), why (root cause), and what to do next (solution).",
  "ticket_priority": "One of: Low, Medium, High, Critical. Use High/Critical for widespread pipeline failures, infra/runner outages, auth/permission blocks; Medium for config/reporting/parsing; Low for cosmetic/non-blocking."
}
"""


# Convenience function for utils.py
def analyze_summaries(summaries: list[str], context: Dict[str, Any] | None = None) -> Dict[str, str]:
    """Invoke agent with summaries + optional context, return parsed JSON."""
    try:
        agent = _get_agent()
        if agent is None:
            raise RuntimeError("Agent disabled/unavailable")

        context_block = ""
        if context:
            safe_context = {
                k: v for k, v in context.items()
                if v is not None and v != ""
            }
            if safe_context:
                context_block = "Context (do not invent values):\n" + json.dumps(safe_context, indent=2) + "\n\n"

        prompt = context_block + "Debug these pipeline summaries:\n" + "\n".join(summaries)
        
        result = agent.invoke({
            "messages": [HumanMessage(content=prompt)]
        })
        
        json_str = result["messages"][-1].content.strip()
        output = json.loads(json_str)

        allowed_categories = {
            "Configuration",
            "Source Control",
            "Cleanup",
            "Reporting",
            "Parsing",
            "Build",
            "Execution Environment",
            "Miscellaneous",
        }

        def _nonempty(val: Any) -> str | None:
            if isinstance(val, str) and val.strip():
                return val.strip()
            return None

        def _default_summary() -> str:
            for s in summaries:
                if isinstance(s, str) and s.strip():
                    return s.strip()
            return "Pipeline job failed; review logs for the first failing step."

        def _default_solution() -> str:
            return (
                "Review the first failure in the job logs and fix the root cause. "
                "Re-run the pipeline after applying the fix."
            )

        summary = _nonempty(output.get("summary")) or _default_summary()
        category = _nonempty(output.get("category")) or "Miscellaneous"
        if category.lower() == "others":
            category = "Miscellaneous"
        if category not in allowed_categories:
            category = "Miscellaneous"

        solution = _nonempty(output.get("solution")) or _default_solution()

        ctx = context or {}
        pipeline_id = ctx.get("pipeline_id")
        job_id = ctx.get("job_id")
        job_name = ctx.get("job_name")
        ticket_subject = _nonempty(output.get("ticket_subject"))
        if not ticket_subject:
            base = job_name or job_id or "pipeline job"
            ticket_subject = f"GitLab {base} failed"
            if pipeline_id:
                ticket_subject += f" (pipeline {pipeline_id})"

        ticket_description = _nonempty(output.get("ticket_description"))
        if not ticket_description:
            lines = ["Pipeline/Job failure detected."]
            for k in ("pipeline_url", "job_url"):
                v = ctx.get(k)
                if isinstance(v, str) and v.strip():
                    label = "Pipeline URL" if k == "pipeline_url" else "Job URL"
                    lines.append(f"{label}: {v.strip()}")
            lines.append("\nSummary:\n" + summary)
            lines.append("\nRecommended fix:\n" + solution)
            ticket_description = "\n".join(lines).strip()

        ticket_priority = _nonempty(output.get("ticket_priority")) or "Medium"
        if ticket_priority.lower() not in {"low", "medium", "high", "critical"}:
            ticket_priority = "Medium"
                
        logger.info("Agent analysis complete: %s", category)
        normalized = {
            "summary": summary,
            "category": category,
            "solution": solution,
            "ticket_subject": ticket_subject,
            "ticket_description": ticket_description,
            "ticket_priority": ticket_priority.title(),
        }
        return normalized
        
    except json.JSONDecodeError as e:
        logger.error("Agent JSON parse error: %s", e)
        return {
            "summary": "Analysis failed",
            "category": "Miscellaneous",
            "solution": "Check logs manually and identify the first failing step.",
            "ticket_subject": "Pipeline job failed (AI parse error)",
            "ticket_description": "AI could not parse the analysis response into JSON. Please review the job logs manually and capture the first failing error line and stack trace.",
            "ticket_priority": "Medium",
        }
    except Exception as e:
        logger.error("Agent invocation failed: %s", e)
        return {
            "summary": "Agent error",
            "category": "Miscellaneous",
            "solution": "Contact support and provide the full job logs for manual triage.",
            "ticket_subject": "Pipeline job failed (AI invocation error)",
            "ticket_description": "AI analysis invocation failed. Please review the job logs manually and include the failing command/output, runner details, and pipeline/job URLs.",
            "ticket_priority": "Medium",
        }
