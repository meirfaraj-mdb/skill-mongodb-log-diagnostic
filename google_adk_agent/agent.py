"""Google ADK orchestration wrapper around the shared diagnostic pipeline.

Streaming: Agent Engine ``stream_query`` emits one event per model turn, tool
call and tool result. A single ``stage="all"`` call therefore shows nothing until
the whole pipeline returns. By default the agent runs the stages one by one
(download -> extract -> observability -> report, the same split as
deploy/gcp/workflow.yaml) so the client sees a call/result pair and a status line
per stage. Set MONGODB_LOG_DIAG_ADK_STAGEWISE=false to restore the single-call tools.

Model calls: the orchestration model is wrapped by agent/adk_streaming.py so every call is streamed
(streamGenerateContent), even when the request's run_config does not ask for SSE (ADK's default is a
non-streamed generateContent: "Sending out request ... stream: False"). MONGODB_LOG_DIAG_ADK_STREAM=false
restores ADK's per-request choice.

Keep-alive: while a stage tool runs, the agent sends a keep-alive event on the response stream every
MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS (default 30, 0 = off; google_adk_agent/keepalive.py), so bytes reach
the client during long stages. Each one is logged as ``ADK keepalive sent``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Literal

from .runtime import configure_gcp_runtime

logger = logging.getLogger(__name__)

_FALSE = {"0", "false", "no", "off"}


def _diag():
    """agent.runtime_diagnostics (bundled pipeline package), or None when it cannot be imported."""
    try:
        from agent import runtime_diagnostics
    except Exception:  # diagnostics must never break the agent
        return None
    return runtime_diagnostics


# Once per uvicorn worker process: pid, limits, and what a previous (dead) worker was doing.
if _diag() is not None:
    _diag().log_worker_start("adk")
try:  # once per worker: which bundled skills are present (a warning per missing file)
    from agent import skills as _skills
    _skills.log_inventory()
except Exception:  # noqa: BLE001 - the inventory must never break the agent
    logger.warning("Skills inventory unavailable", exc_info=True)


def _split_cluster_summary() -> bool:
    """Stagewise ADK: run the cluster summary as its own request (stage cluster-summary) after report.

    The report request then covers only the node reports. The summary model call (every node report
    in one prompt, the longest single call) gets its own short request: if it fails or the instance is
    replaced, only that call is lost, and re-running stage cluster-summary keeps the stored node reports.
    MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY=false restores one report request with the summary.
    """
    return (_stagewise()
            and os.environ.get("MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY", "true").strip().lower() not in _FALSE
            and os.environ.get("MONGODB_LOG_DIAG_CLUSTER_SUMMARY", "true").strip().lower() not in _FALSE)


def _run(stage: str, log_date: str | None = None, skip_existing: bool = True) -> dict:
    """Run a deterministic pipeline stage and return an execution receipt."""
    configure_gcp_runtime()
    from agent.handler import run_pipeline

    event = {"stage": stage, "log_date": log_date, "skip_existing": skip_existing,
             "force_reextract": not skip_existing, "refresh_observability": not skip_existing}
    if stage == "report" and _split_cluster_summary():
        event["defer_cluster_summary"] = True
    if stage == "cluster-summary":
        # Node reports are never redone here; skip_existing=false only rebuilds the summary.
        event = {"stage": stage, "log_date": log_date, "force_report": not skip_existing}
    return run_pipeline(event)


def _run_tracked(stage: str, log_date: str | None = None, skip_existing: bool = True) -> dict:
    """``_run`` with step/memory diagnostics (agent/runtime_diagnostics.py) around the whole stage.

    Complements shutdown_diagnostics (SIGTERM, request ended, detached finish): this records the
    current pipeline step in a state file, so the worker that replaces a dead one logs what it was doing.
    """
    diag = _diag()
    if diag is not None:
        diag.stage_started(stage, log_date=log_date, skip_existing=skip_existing)
    outcome = "failed"
    try:
        result = _run(stage, log_date, skip_existing)
        outcome = "completed"
        return result
    finally:
        if diag is not None:
            diag.stage_finished(stage, outcome)


def _invocation_id(tool_context) -> str | None:
    """ADK invocation id of the current user request (one per stream_query), when ADK passed a ToolContext."""
    for attr in ("invocation_id",):
        value = getattr(tool_context, attr, None)
        if value:
            return str(value)
    ctx = getattr(tool_context, "_invocation_context", None)
    value = getattr(ctx, "invocation_id", None)
    return str(value) if value else None


async def _run_off_loop(stage: str, log_date: str | None, skip_existing: bool = True, tool_context=None) -> dict:
    """Run the blocking pipeline in a worker thread so ADK keeps streaming events.

    A synchronous tool would hold the event loop for the whole stage and delay every
    event, including the function_call event that tells the client the stage started.
    """
    started = time.monotonic()
    request = _invocation_id(tool_context)
    logger.info("ADK stage start stage=%s log_date=%s skip_existing=%s request=%s", stage, log_date, skip_existing,
                request)
    try:
        from .shutdown_diagnostics import run_in_thread
        result = await run_in_thread(stage, log_date, _run_tracked, stage, log_date, skip_existing, request=request)
    except Exception as error:  # report it as a tool result instead of aborting the stream
        elapsed = round(time.monotonic() - started, 1)
        logger.exception("ADK stage failed stage=%s log_date=%s elapsed_s=%s", stage, log_date, elapsed)
        return {"stage": stage, "log_date": log_date, "status": "failed",
                "error": f"{type(error).__name__}: {str(error)[:500]}", "elapsed_seconds": elapsed}
    elapsed = round(time.monotonic() - started, 1)
    logger.info("ADK stage done stage=%s log_date=%s elapsed_s=%s", stage, result.get("log_date"), elapsed)
    return {**result, "status": result.get("status", "completed"), "elapsed_seconds": elapsed}


async def run_daily_diagnostics(log_date: str | None = None, tool_context=None) -> dict:
    """Run the daily pipeline in one call (omitted date means D-1 in configured timezone)."""
    return await _run_off_loop("all", log_date, tool_context=tool_context)


async def run_existing_bucket_diagnostics(log_date: str, tool_context=None) -> dict:
    """Analyze GCS logs at <prefix>/<date>/<host>/<log>.gz without Atlas access.

    Set MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket and provide a date.
    """
    return await _run_off_loop("all", log_date, tool_context=tool_context)


async def run_diagnostic_stage(
    stage: Literal["download", "extract", "observability", "report", "cluster-summary"],
    log_date: str | None = None,
    skip_existing: bool = True,
    tool_context=None,
) -> dict:
    """Run one pipeline stage for a YYYY-MM-DD date and return its receipt.

    An omitted log_date means D-1 in the configured timezone; the resolved date is
    returned in the receipt as log_date and must be reused for the following stages.
    The receipt has status "completed" or "failed" (with error) and elapsed_seconds.
    """
    return await _run_off_loop(stage, log_date, skip_existing, tool_context)


async def track_issue(
    action: Literal["start", "ignore", "done", "list"],
    issue_id: str | None = None,
    note: str | None = None,
    cluster: str | None = None,
    tool_context=None,
) -> dict:
    """Mark an issue of the reports as on the way (start) or ignored (ignore), stop tracking it (done), or list them.

    issue_id is the Track ID shown in the findings table, for example 8A3F21BC or high-cpu (not needed for list).
    note is an optional short comment. cluster is needed only when the deployment covers several clusters.
    """
    def run() -> dict:
        configure_gcp_runtime()
        from agent.track import track_for_chat
        return track_for_chat(action, issue_id, note, cluster, tool_context)
    return await asyncio.to_thread(run)


def _stagewise() -> bool:
    return os.environ.get("MONGODB_LOG_DIAG_ADK_STAGEWISE", "true").strip().lower() not in _FALSE


def _existing_bucket_mode() -> bool:
    return os.environ.get("MONGODB_LOG_DIAG_INPUT_MODE", "atlas_api").strip().lower() == "existing_bucket"


_LEGACY_INSTRUCTION = (
    "You operate the MongoDB Atlas log diagnostic workflow. "
    "For a daily Atlas API run, call run_daily_diagnostics. "
    "When the user asks to analyze existing GCS data without Atlas API access, "
    "call run_existing_bucket_diagnostics and require a date. For a requested backfill or "
    "recovery, call run_diagnostic_stage with exactly one requested stage. In existing-bucket mode, "
    "do not run observability because it deliberately has no MongoDB or Atlas access. "
    "Do not claim a run completed until the tool returns. Summarize only tool results."
)


def _stagewise_instruction(existing_bucket: bool) -> str:
    if existing_bucket:
        sequence = (
            "This deployment analyzes logs already stored in GCS without Atlas API access. "
            "A full run requires a YYYY-MM-DD date from the user; ask for it if missing. "
            "Call run_diagnostic_stage with stage extract, then report"
            + (", then cluster-summary" if _split_cluster_summary() else "") + ", with that date. "
            "Never run download or observability in this mode.\n"
        )
    else:
        stages = ["download", "extract", "observability", "report"] + (
            ["cluster-summary"] if _split_cluster_summary() else [])
        sequence = (
            f"For a full or daily run, call run_diagnostic_stage {len(stages)} times, one call per turn, in "
            f"this order: {', '.join(stages)}. Pass the user's date to download, or omit it "
            "for yesterday (D-1); then pass the log_date returned by download to every later stage.\n"
        )
    if _split_cluster_summary():
        sequence += (
            "The report stage writes the node reports only; the cluster-summary stage then writes the "
            "cluster summary and sends the notifications. Always call cluster-summary after a completed "
            "report, even when report says nothing was regenerated. If report failed, do not call "
            "cluster-summary. If cluster-summary fails, report its error and say it can be re-run alone "
            "(stage cluster-summary, same date): the node reports are kept.\n"
        )
    return (
        "You operate the MongoDB Atlas log diagnostic workflow. The user sees your messages live, "
        "so report progress as you go.\n"
        + sequence +
        "Before each stage call, write one short line such as 'Starting extract for 2026-11-30.' "
        "After each result, write one line with the stage, its status and elapsed_seconds.\n"
        "If a stage returns status failed: after a failed extract continue with the next stage "
        "(as the scheduled workflow does) and say so; after any other failure stop and report the error.\n"
        "For a requested backfill or recovery of a single stage, call run_diagnostic_stage only for that "
        "stage. Pass skip_existing=false only when the user asks to force or redo the work.\n"
        "Do not claim a stage or run completed until its tool returns. Summarize only tool results; "
        "end with a short summary of all stages."
    )


def _adk_provider() -> str:
    """MONGODB_LOG_DIAG_ADK_PROVIDER: vertex (default, Gemini on Vertex AI) or local (LiteLLM, e.g. Ollama Gemma)."""
    value = os.environ.get("MONGODB_LOG_DIAG_ADK_PROVIDER", "").strip().lower() or "vertex"
    if value not in ("vertex", "local"):
        raise ValueError("MONGODB_LOG_DIAG_ADK_PROVIDER must be vertex or local")
    return value


def _local_orchestration_model():
    """Local orchestration model (agent/adk_model.py); reports keep MONGODB_LOG_DIAG_LLM_PROVIDER."""
    configure_gcp_runtime()
    from agent.adk_model import build_local_adk_model
    return build_local_adk_model()


def _orchestration_model_from_env():
    """Load ADK model settings from env without accessing the Atlas secret."""
    if _adk_provider() == "local":
        return _local_orchestration_model()
    configure_gcp_runtime()
    if os.environ.get("MONGODB_LOG_DIAG_LLM_PROVIDER", "vertex").strip().lower() != "vertex":
        raise ValueError("ADK orchestration requires MONGODB_LOG_DIAG_LLM_PROVIDER=vertex "
                         "(or MONGODB_LOG_DIAG_ADK_PROVIDER=local for a local orchestration model)")
    # ADK must use Gemini, even if the report pipeline uses a Claude Vertex model.
    model = os.environ.get("MONGODB_LOG_DIAG_ADK_MODEL", "").strip()
    if model.startswith("publishers/google/models/"):
        model = model.removeprefix("publishers/google/models/")
    if not model.startswith("gemini-") or "/" in model or ":" in model:
        raise ValueError("Set MONGODB_LOG_DIAG_ADK_MODEL to an accessible Gemini model")
    project = (os.environ.get("MONGODB_LOG_DIAG_VERTEX_PROJECT")
               or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    location = (os.environ.get("MONGODB_LOG_DIAG_VERTEX_LOCATION")
                or os.environ.get("VERTEX_LOCATION") or "us-central1")
    if not project:
        raise ValueError("Set MONGODB_LOG_DIAG_VERTEX_PROJECT or GOOGLE_CLOUD_PROJECT")
    os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "TRUE"
    os.environ["GOOGLE_CLOUD_PROJECT"] = project
    os.environ["GOOGLE_CLOUD_LOCATION"] = location
    logger.info("ADK orchestration configured model=%s project=%s location=%s", model, project, location)
    return model


def _streamed(model):
    """Wrap the orchestration model so every call streams (agent/adk_streaming.py); unchanged on failure."""
    try:
        from agent.adk_streaming import streaming_model
    except Exception as exc:  # noqa: BLE001 - the bundled package is optional for this wrapper
        logger.warning("ADK model streaming wrapper not importable (%s); ADK decides per request",
                       type(exc).__name__)
        return model
    return streaming_model(model)


def build_root_agent():
    """Construct the ADK agent with non-secret model configuration."""
    model = _streamed(_orchestration_model_from_env())
    from google.adk.agents import LlmAgent
    from .keepalive import keepalive_agent_class, keepalive_seconds
    interval = keepalive_seconds()
    if interval > 0:
        LlmAgent = keepalive_agent_class(LlmAgent)  # noqa: N806 - same constructor, keep-alive events added
        logger.info("ADK keepalive every %.0fs on the response stream while a stage runs "
                    "(MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS, 0 = off)", interval)
    else:
        logger.info("ADK keepalive off (MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS=0): no byte is sent while a stage "
                    "runs")

    if _stagewise():
        instruction = _stagewise_instruction(_existing_bucket_mode())
        tools = [run_diagnostic_stage, track_issue]
    else:
        instruction = _LEGACY_INSTRUCTION
        tools = [run_daily_diagnostics, run_existing_bucket_diagnostics, run_diagnostic_stage, track_issue]
    from agent.track import CHAT_INSTRUCTION
    instruction += CHAT_INSTRUCTION
    logger.info("ADK tools=%s stagewise=%s", [t.__name__ for t in tools], _stagewise())

    return LlmAgent(
        name="mongodb_log_diagnostic",
        model=model,
        description=("Runs MongoDB Atlas log diagnostics and uploads reports to Google Cloud Storage."
                     if _adk_provider() == "vertex" else
                     "Runs MongoDB Atlas log diagnostics and writes the reports to the configured storage."),
        instruction=instruction,
        tools=tools,
    )


root_agent = build_root_agent()
