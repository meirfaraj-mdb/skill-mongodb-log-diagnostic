"""Model selection for the Google ADK orchestration agent when it runs on a local model.

MONGODB_LOG_DIAG_ADK_PROVIDER=vertex (default) keeps the Gemini-on-Vertex behaviour in
google_adk_agent/agent.py. MONGODB_LOG_DIAG_ADK_PROVIDER=local:

- MONGODB_LOG_DIAG_ADK_MODEL empty or "embedded" (default): the model runs inside the agent process
  (agent/adk_embedded.py), the same GGUF as the local reports (MONGODB_LOG_DIAG_LOCAL_LLM_MODEL,
  default Gemma 4 12B). No server, no LiteLLM; loaded once and shared with the report stage.
- MONGODB_LOG_DIAG_ADK_MODEL=ollama_chat/<model> or openai/<model>: optional external server through
  ADK's LiteLlm connector (pip install litellm), base URL MONGODB_LOG_DIAG_ADK_LOCAL_BASE_URL.
  Use ollama_chat/, not ollama/ (it can loop on tool calls); the model must support tool calling.
  Every LiteLlm call is streamed (agent/adk_streaming.py). The in-process model has no connection to keep
  open, so it answers in one piece.

Never contacts Google Cloud.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

ADK_PROVIDERS = ("vertex", "local")
DEFAULT_LOCAL_ADK_MODEL = "embedded"
_DEFAULT_BASE_URLS = {"ollama_chat": "http://localhost:11434", "ollama": "http://localhost:11434",
                      "openai": "http://localhost:8000/v1"}


def adk_provider() -> str:
    """MONGODB_LOG_DIAG_ADK_PROVIDER: vertex (default) or local."""
    value = os.environ.get("MONGODB_LOG_DIAG_ADK_PROVIDER", "").strip().lower() or "vertex"
    if value not in ADK_PROVIDERS:
        raise ValueError("MONGODB_LOG_DIAG_ADK_PROVIDER must be vertex or local")
    return value


def local_adk_settings() -> dict:
    """Validated non-secret settings of the local orchestration model (no import of ADK/LiteLLM)."""
    model = os.environ.get("MONGODB_LOG_DIAG_ADK_MODEL", "").strip() or DEFAULT_LOCAL_ADK_MODEL
    if model == DEFAULT_LOCAL_ADK_MODEL:
        from .embedded_llm import embedded_settings
        return {"model": model, "prefix": "embedded", "embedded": embedded_settings()}
    prefix, sep, name = model.partition("/")
    if not sep or not name or prefix not in _DEFAULT_BASE_URLS:
        raise ValueError("With MONGODB_LOG_DIAG_ADK_PROVIDER=local, set MONGODB_LOG_DIAG_ADK_MODEL to embedded "
                         "(in-process, default) or a LiteLLM model string such as ollama_chat/gemma4:12b")
    if prefix == "ollama":
        logger.warning("ADK local model %s uses ollama/: prefer ollama_chat/ (ollama/ can loop on tool calls)", model)
    from .llm import resolve_local_llm_base_url
    api = "openai" if prefix == "openai" else "ollama"
    raw = os.environ.get("MONGODB_LOG_DIAG_ADK_LOCAL_BASE_URL", "").strip()
    report_api = os.environ.get("MONGODB_LOG_DIAG_LOCAL_LLM_API", "").strip().lower() or "ollama"
    if not raw and report_api == api:  # same server as the local report model
        raw = os.environ.get("MONGODB_LOG_DIAG_LOCAL_LLM_BASE_URL", "").strip()
    base_url = resolve_local_llm_base_url(raw or _DEFAULT_BASE_URLS[prefix], api)
    return {"model": model, "prefix": prefix, "base_url": base_url}


def build_local_adk_model():
    """ADK model object: in-process EmbeddedAdkLlm (default) or LiteLlm for an external server."""
    settings = local_adk_settings()
    if settings["prefix"] == "embedded":
        from .adk_embedded import EmbeddedAdkLlm
        logger.info("ADK orchestration configured provider=local model=embedded (%s, in-process)",
                    settings["embedded"]["model"])
        return EmbeddedAdkLlm()
    if settings["prefix"].startswith("ollama"):
        # LiteLLM reads OLLAMA_API_BASE for some calls even when api_base is passed.
        os.environ["OLLAMA_API_BASE"] = settings["base_url"]
    kwargs = {"model": settings["model"], "api_base": settings["base_url"]}
    if settings["prefix"] == "openai":
        kwargs["api_key"] = os.environ.get("LOCAL_LLM_API_KEY") or "local"  # servers without auth ignore it
    try:
        from google.adk.models.lite_llm import LiteLlm
    except ImportError as exc:  # pragma: no cover - depends on the installed extras
        raise RuntimeError(f"MONGODB_LOG_DIAG_ADK_MODEL={settings['model']} needs LiteLLM: pip install litellm "
                           "(or use MONGODB_LOG_DIAG_ADK_MODEL=embedded, no server)") from exc
    logger.info("ADK orchestration configured provider=local model=%s endpoint=%s",
                settings["model"], settings["base_url"])
    from .adk_streaming import streaming_instance
    return streaming_instance(LiteLlm, **kwargs)  # every call streamed (agent/adk_streaming.py)
