"""Optional asynchronous Batch API for report generation (about 50% of the on-demand price).

MONGODB_LOG_DIAG_LLM_BATCH=true (or CLI --batch) sends the node reports of a run as ONE batch and
each cluster-summary call as its own batch. Results arrive asynchronously (most batches end
within an hour; the provider limit is 24 h), so this suits scheduled runs, not interactive ones.

Supported: direct Anthropic (Message Batches API) and Vertex AI (Claude and Gemini batch
prediction jobs, staged in Cloud Storage). Bedrock and the Claude CLI always use on-demand calls.

Every provider-specific detail lives in the LLM class (`_run_batch`); this module only drives
the turns: first answers in one batch, max-token continuations in the next batch (only for the
requests that need one), then on-demand fallback for requests that failed, expired or timed out
(MONGODB_LOG_DIAG_LLM_BATCH_FALLBACK_SYNC, default true).
"""
from __future__ import annotations

import time

from .common import logger

TRUNCATED = {"max_tokens", "MAX_TOKENS"}
DEFAULT_POLL_SECONDS = 30
DEFAULT_TIMEOUT_SECONDS = 3600


class BatchError(RuntimeError):
    """A batch, or one request of a batch, did not return a usable answer."""


def _bool_setting(config: dict, key: str, env: str, default: bool) -> bool:
    value = config.get(key)
    if value is None:
        from .env_bool import parse_bool_env
        return parse_bool_env(env, default=default)
    return bool(value)


def _int_setting(config: dict, key: str, env: str, default: int) -> int:
    import os
    value = config.get(key)
    if value is None or value == "":
        value = os.environ.get(env, "").strip() or default
    try:
        value = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{env} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"{env} must be positive")
    return value


def settings(config: dict) -> dict:
    """Batch settings from the config (env fallback for directly built LLM objects)."""
    return {
        "enabled": _bool_setting(config, "llm_batch", "MONGODB_LOG_DIAG_LLM_BATCH", False),
        "fallback_sync": _bool_setting(config, "llm_batch_fallback_sync",
                                       "MONGODB_LOG_DIAG_LLM_BATCH_FALLBACK_SYNC", True),
        "poll_seconds": _int_setting(config, "llm_batch_poll_seconds",
                                     "MONGODB_LOG_DIAG_LLM_BATCH_POLL_SECONDS", DEFAULT_POLL_SECONDS),
        "timeout_seconds": _int_setting(config, "llm_batch_timeout_seconds",
                                        "MONGODB_LOG_DIAG_LLM_BATCH_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
    }


def wait(poll, done, settings: dict, label: str, cancel=None, sleep=time.sleep, clock=time.monotonic):
    """Poll until done(state); on timeout cancel (best effort) and raise BatchError."""
    started = clock()
    state = poll()
    while not done(state):
        if clock() - started >= settings["timeout_seconds"]:
            logger.warning("%s still running after %ds: cancelling (MONGODB_LOG_DIAG_LLM_BATCH_TIMEOUT_SECONDS)",
                           label, settings["timeout_seconds"])
            if cancel is not None:
                try:
                    cancel()
                except Exception as exc:  # cancellation is best effort
                    logger.warning("%s cancel failed error_type=%s", label, type(exc).__name__)
            raise BatchError(f"{label} timed out after {settings['timeout_seconds']}s")
        sleep(settings["poll_seconds"])
        state = poll()
    logger.info("%s ended elapsed=%.0fs", label, clock() - started)
    return state


def generate_many(llm, system_prompt: str, users: list[str]) -> list:
    """One answer (str) or Exception per user prompt, in order.

    llm provides: max_continuations, batch_settings, _run_batch(system, message_lists, turn) ->
    [(text, stop) | Exception], _batch_user(text), _batch_assistant(text) and _sync_generate().
    """
    states = [{"user": u, "messages": [llm._batch_user(u)], "parts": [], "error": None, "done": False}
              for u in users]
    for turn in range(llm.max_continuations + 1):
        pending = [s for s in states if not s["done"]]
        if not pending:
            break
        logger.info("LLM batch turn=%d requests=%d", turn, len(pending))
        try:
            results = llm._run_batch(system_prompt, [s["messages"] for s in pending], turn)
        except Exception as exc:  # submit/poll/download failure: the whole turn failed
            logger.warning("LLM batch turn=%d failed error_type=%s error=%s", turn, type(exc).__name__,
                           str(exc)[:300])
            for s in pending:
                s["error"], s["done"] = exc, True
            break
        for s, result in zip(pending, results):
            if isinstance(result, Exception) or result is None:
                s["error"], s["done"] = result or BatchError("batch returned no result"), True
                continue
            text, stop = result
            s["parts"].append(text)
            if stop not in TRUNCATED or turn == llm.max_continuations:
                s["done"] = True
            else:
                from .llm import CONTINUE
                s["messages"] = s["messages"] + [llm._batch_assistant(text), llm._batch_user(CONTINUE)]
    out = []
    fallback = llm.batch_settings["fallback_sync"]
    for index, s in enumerate(states):
        if s["error"] is None:
            out.append("".join(s["parts"]))
            continue
        if not fallback:
            out.append(s["error"])
            continue
        logger.warning("LLM batch request %d failed (%s); using an on-demand call "
                       "(MONGODB_LOG_DIAG_LLM_BATCH_FALLBACK_SYNC=false disables this)",
                       index, type(s["error"]).__name__)
        try:
            out.append(llm._sync_generate(system_prompt, s["user"]))
        except Exception as exc:
            out.append(exc)
    return out


def generate_one(llm, system_prompt: str, user_content: str) -> str:
    result = generate_many(llm, system_prompt, [user_content])[0]
    if isinstance(result, Exception):
        raise result
    return result
