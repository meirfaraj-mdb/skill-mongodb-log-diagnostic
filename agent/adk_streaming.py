"""Streamed model calls for the ADK orchestration agent, whatever the request's run_config says.

ADK (1.39) calls ``llm.generate_content_async(request, stream=run_config.streaming_mode == SSE)``. Agent
Engine ``stream_query`` without ``run_config={"streaming_mode": "sse"}`` therefore sends every orchestration
turn as one non-streamed ``generateContent`` call (log: ``Sending out request, model: ..., stream: False``):
nothing flows on the connection until the whole answer is generated, the pattern that egress gateways and
proxies cut on idle timeout.

``streaming_class(base)`` subclasses the model class ADK would use (Gemini, Claude, LiteLlm) so that every
call is made with ``stream=True`` (``streamGenerateContent?alt=sse``):

- the request asked for SSE: every chunk is forwarded, unchanged;
- it did not: the partial chunks are consumed here and only the complete (non-partial) responses are
  yielded, which is what ADK expects from a non-streamed call. Tool calls run from the final aggregated
  response in both cases.

MONGODB_LOG_DIAG_ADK_STREAM=false (default true) keeps ADK's own choice.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_FALSE = {"0", "false", "no", "off"}
_CLASSES: dict[type, type] = {}


def adk_stream_enabled() -> bool:
    """MONGODB_LOG_DIAG_ADK_STREAM (default true)."""
    return os.environ.get("MONGODB_LOG_DIAG_ADK_STREAM", "").strip().lower() not in _FALSE


def streaming_class(base):
    """Subclass of the ADK model class ``base`` whose calls are always streamed; None if ``base`` is not one."""
    if not isinstance(base, type) or not hasattr(base, "generate_content_async"):
        return None
    if base in _CLASSES.values():
        return base
    cls = _CLASSES.get(base)
    if cls is not None:
        return cls

    class StreamingLlm(base):  # type: ignore[misc, valid-type]
        async def generate_content_async(self, llm_request, stream: bool = False):
            responses = super().generate_content_async(llm_request, stream=True)
            partial = 0
            try:
                async for response in responses:
                    if not stream and getattr(response, "partial", False):
                        partial += 1  # the caller expects complete responses only
                        continue
                    yield response
            finally:
                await responses.aclose()
            if partial:
                logger.debug("ADK model streamed call model=%s partial_chunks=%d forwarded=%s",
                             getattr(self, "model", "?"), partial, stream)

    StreamingLlm.__name__ = StreamingLlm.__qualname__ = f"Streaming{base.__name__}"
    _CLASSES[base] = StreamingLlm
    return StreamingLlm


def _resolve(model: str):
    """The BaseLlm subclass ADK would build for ``model`` (google.adk.models.registry.LLMRegistry)."""
    from google.adk.models.registry import LLMRegistry
    return LLMRegistry.resolve(model)


def streaming_model(model):
    """ADK model name -> instance of the streaming subclass of the class ADK resolves it to.

    Returns ``model`` unchanged (ADK then decides per request) when streaming is disabled or the class cannot
    be resolved; a warning says so.
    """
    if not isinstance(model, str) or not adk_stream_enabled():
        return model
    try:
        base = _resolve(model)
    except Exception as exc:  # noqa: BLE001 - never block the agent on the wrapper
        logger.warning("ADK model %s: streaming wrapper not available (%s: %s); calls stream only when the "
                       "request sets run_config streaming_mode=sse", model, type(exc).__name__, exc)
        return model
    cls = streaming_class(base)
    if cls is None:
        logger.warning("ADK model %s: %r is not an ADK model class; streaming wrapper not applied", model, base)
        return model
    logger.info("ADK model %s: %s, every model call is streamed", model, cls.__name__)
    return cls(model=model)


def streaming_instance(base, **kwargs):
    """``base(**kwargs)`` built from its streaming subclass (``base`` itself when disabled or not a class)."""
    cls = streaming_class(base) if adk_stream_enabled() else None
    if cls is None:
        return base(**kwargs)
    logger.info("ADK model %s: %s, every model call is streamed", kwargs.get("model"), cls.__name__)
    return cls(**kwargs)
