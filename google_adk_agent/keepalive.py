"""Keep-alive events on the Agent Engine response stream while a stage tool runs.

A stage tool (run_diagnostic_stage) runs for minutes in a worker thread. During that time ADK yields no
event, so the stream_query response carries no byte between the function_call event and the tool result.
The log heartbeats (shutdown_diagnostics, runtime_diagnostics) only write to the container log; nothing
reaches the connection.

``keepalive_stream`` forwards the events of the agent and, whenever nothing was sent for
MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS (default 30, 0 = off), yields a keep-alive event: a *partial* ADK event
(never stored in the session, never sent to the model) whose custom_metadata ``mongodb_log_diag_keepalive``
holds the running stage, step and elapsed time. Each one is logged (``ADK keepalive sent``), so the log
shows exactly what went on the wire.

The agent's own events stay in lockstep: the agent generator runs in ONE task (so tracing context variables
stay in one Context), and it is resumed only after the runner has processed the previous event (the runner
stores the event in the session before the next model call reads it).

If the stream is closed before the agent finished, ``ADK response stream closed before the agent finished``
logs the request time, the keep-alives sent and how long ago data was last sent. A request cut although a
keep-alive was sent seconds before is a total request deadline, not an idle timeout: pings cannot extend it.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time

logger = logging.getLogger(__name__)

METADATA_KEY = "mongodb_log_diag_keepalive"
_DEFAULT_SECONDS = 30.0
_MIN_SECONDS = 5.0
_FALSE = {"0", "false", "no", "off"}
_ITEM, _DONE, _ERROR = "item", "done", "error"


def keepalive_seconds() -> float:
    """MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS: 30 by default, 0 disables, values under 5 become 5."""
    raw = os.environ.get("MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS=%r is not a number: using %.0f", raw,
                       _DEFAULT_SECONDS)
        return _DEFAULT_SECONDS
    return 0.0 if value <= 0 else max(value, _MIN_SECONDS)


def keepalive_text() -> bool:
    """MONGODB_LOG_DIAG_ADK_KEEPALIVE_TEXT=true also puts a short text line in each keep-alive (default false)."""
    return os.environ.get("MONGODB_LOG_DIAG_ADK_KEEPALIVE_TEXT", "false").strip().lower() not in _FALSE


def status() -> dict:
    """Running stages and pipeline step, from the diagnostics modules when importable."""
    info: dict = {}
    try:
        from .shutdown_diagnostics import active_stages
        info["stages"] = active_stages()
    except Exception:  # diagnostics never break the stream
        pass
    try:
        from agent import runtime_diagnostics as diag
        cur = diag.current()
        if cur.get("step") and cur.get("step") != "idle":
            info["step"] = cur.get("step")
            if cur.get("node"):
                info["node"] = cur.get("node")
    except Exception:
        pass
    return info


def describe(meta: dict) -> str:
    stages = ", ".join(meta.get("stages") or []) or "none"
    step = f" step={meta['step']}" if meta.get("step") else ""
    node = f" node={meta['node']}" if meta.get("node") else ""
    return f"keepalive n={meta.get('n')} request_elapsed_s={meta.get('request_elapsed_s')} stages=[{stages}]{step}{node}"


async def keepalive_stream(source, make_event, interval: float, invocation: str | None = None):
    """Yield the items of async generator ``source``; after ``interval`` seconds without one, yield
    ``make_event(meta)`` (meta: n, request_elapsed_s, idle_s, stages, step, node)."""
    if interval <= 0:
        async with contextlib.aclosing(source) as items:
            async for item in items:
                yield item
        return
    out: asyncio.Queue = asyncio.Queue()
    resume: asyncio.Queue = asyncio.Queue()

    async def pump():
        try:
            async with contextlib.aclosing(source) as items:
                async for item in items:
                    await out.put((_ITEM, item))
                    await resume.get()  # lockstep: continue only after the consumer handled the item
            await out.put((_DONE, None))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - handed to the consumer, which re-raises it
            await out.put((_ERROR, exc))

    task = asyncio.create_task(pump(), name=f"adk-keepalive-{invocation or 'request'}")
    started = last_sent = time.monotonic()
    sent = 0
    finished = False
    try:
        while True:
            wait = max(interval - (time.monotonic() - last_sent), 0.0)
            try:
                kind, value = await asyncio.wait_for(out.get(), timeout=wait)
            except asyncio.TimeoutError:
                now = time.monotonic()
                sent += 1
                meta = {"n": sent, "request_elapsed_s": round(now - started), "idle_s": round(now - last_sent),
                        **status()}
                logger.info("ADK keepalive sent invocation=%s n=%d request_elapsed_s=%.0f idle_s=%.0f stages=%s "
                            "step=%s", invocation, sent, now - started, now - last_sent, meta.get("stages"),
                            meta.get("step"))
                yield make_event(meta)
                last_sent = time.monotonic()
                continue
            if kind == _ITEM:
                yield value
                last_sent = time.monotonic()
                resume.put_nowait(None)
            elif kind == _DONE:
                finished = True
                return
            else:
                finished = True
                raise value
    finally:
        if not finished:
            now = time.monotonic()
            logger.warning(
                "ADK response stream closed before the agent finished invocation=%s request_elapsed_s=%.0f "
                "keepalives_sent=%d last_data_ago_s=%.0f: the platform or the client ended the request. A small "
                "last_data_ago_s means a total request deadline (keep-alives cannot extend it), not an idle "
                "timeout", invocation, now - started, sent, now - last_sent)
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


def keepalive_agent_class(llm_agent_cls):
    """Subclass of ADK's LlmAgent whose event stream carries keep-alive events; the class itself when it
    is not a class (test stand-ins)."""
    if not isinstance(llm_agent_cls, type):
        return llm_agent_cls

    class KeepAliveLlmAgent(llm_agent_cls):  # type: ignore[misc, valid-type]
        async def _run_async_impl(self, ctx):
            interval = keepalive_seconds()
            invocation = getattr(ctx, "invocation_id", None)

            def make_event(meta):
                return keepalive_event(self.name, ctx, meta)

            async with contextlib.aclosing(keepalive_stream(super()._run_async_impl(ctx), make_event, interval,
                                                            invocation)) as events:
                async for event in events:
                    yield event

    return KeepAliveLlmAgent


def keepalive_event(author: str, ctx, meta: dict):
    """A partial ADK event: streamed to the client, not stored in the session, not shown to the model."""
    from google.adk.events.event import Event
    kwargs = {"invocation_id": getattr(ctx, "invocation_id", "") or "", "author": author,
              "branch": getattr(ctx, "branch", None), "partial": True, "custom_metadata": {METADATA_KEY: meta}}
    if keepalive_text():
        from google.genai import types
        kwargs["content"] = types.Content(role="model", parts=[types.Part(text=f"[{describe(meta)}]\n")])
    return Event(**kwargs)
