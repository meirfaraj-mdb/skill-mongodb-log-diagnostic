"""In-process local model (llama.cpp through llama-cpp-python): no server, no network after download.

One GGUF model is loaded once per process and shared by the report stage (agent/llm.py LocalLLM,
api=embedded) and the ADK orchestration agent (agent/adk_embedded.py). Default: Gemma 4 12B instruct,
Q4_K_M (~7.7 GB), downloaded once from Hugging Face into the local cache.

MONGODB_LOG_DIAG_LOCAL_LLM_MODEL is either a path to a .gguf file or <hf-repo>:<file-or-glob>.
Install: pip install -r requirements-local-llm.txt (llama-cpp-python, huggingface-hub).
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .common import logger

DEFAULT_EMBEDDED_MODEL = "bartowski/gemma-4-12B-it-GGUF:gemma-4-12B-it-Q4_K_M.gguf"
DEFAULT_EMBEDDED_NUM_CTX = 65536
_RESERVED_TOKENS = 64          # room for the chat template's closing tokens
_MIN_OUTPUT_TOKENS = 512

_ENGINES: dict = {}
_ENGINES_LOCK = threading.Lock()


def _setting(config: dict, key: str, env: str, default=None):
    value = (config or {}).get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        value = os.environ.get(env)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return value.strip() if isinstance(value, str) else value


def embedded_settings(config: dict | None = None) -> dict:
    """Validated settings from config (pipeline) or MONGODB_LOG_DIAG_LOCAL_LLM_* (ADK agent)."""
    config = config or {}
    model = str(_setting(config, "local_llm_model", "MONGODB_LOG_DIAG_LOCAL_LLM_MODEL", DEFAULT_EMBEDDED_MODEL))
    expanded = os.path.expanduser(model)
    # A path: an existing file, or anything absolute/relative (./, ../, ~/) without a "repo:file" colon.
    is_path = os.path.isfile(expanded) or (
        expanded.lower().endswith(".gguf")
        and (expanded.startswith(("/", "./", "../")) or model.startswith("~") or ":" not in model))
    if is_path:
        source = {"path": str(Path(expanded).resolve())}
    else:
        repo, sep, filename = model.partition(":")
        if not sep or repo.count("/") != 1 or not filename or any(c.isspace() for c in model):
            raise ValueError("MONGODB_LOG_DIAG_LOCAL_LLM_MODEL must be a .gguf file path or "
                             "<huggingface-repo>:<gguf file or glob>, e.g. " + DEFAULT_EMBEDDED_MODEL)
        source = {"repo_id": repo, "filename": filename}
    settings = {
        "model": model, **source,
        "n_ctx": int(_setting(config, "local_llm_num_ctx", "MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX",
                              DEFAULT_EMBEDDED_NUM_CTX)),
        # -1 = every layer on the GPU (Metal/CUDA build); ignored by a CPU-only build.
        "n_gpu_layers": int(_setting(config, "local_llm_gpu_layers", "MONGODB_LOG_DIAG_LOCAL_LLM_GPU_LAYERS", -1)),
        "n_threads": _setting(config, "local_llm_threads", "MONGODB_LOG_DIAG_LOCAL_LLM_THREADS"),
        "cache_dir": _setting(config, "local_llm_cache_dir", "MONGODB_LOG_DIAG_LOCAL_LLM_CACHE_DIR"),
    }
    if settings["n_ctx"] < 4096:
        raise ValueError("MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX must be at least 4096")
    if settings["n_threads"] is not None:
        settings["n_threads"] = int(settings["n_threads"])
    if "path" in source and not os.path.isfile(source["path"]):
        raise ValueError(f"Local model file not found: {source['path']}")
    return settings


def ensure_model_file(settings: dict, hub=None) -> str:
    """Local path of the GGUF: the configured file, or the Hugging Face file (downloaded once, then cached).

    A glob filename (e.g. *Q4_K_M.gguf) must match exactly one file of the repository.
    """
    if "path" in settings:
        return settings["path"]
    if hub is None:
        try:
            import huggingface_hub as hub
        except ImportError as exc:
            raise RuntimeError("Downloading the local model needs huggingface-hub: "
                               "pip install -r requirements-local-llm.txt") from exc
    import fnmatch
    filename = settings["filename"]
    if any(c in filename for c in "*?["):
        matches = [f for f in hub.list_repo_files(settings["repo_id"]) if fnmatch.fnmatch(f, filename)]
        if len(matches) != 1:
            raise ValueError(f"{settings['repo_id']}:{filename} matches {len(matches)} files; name one exactly")
        filename = matches[0]
    logger.info("Local model %s/%s: using the Hugging Face cache (first use downloads several GB)",
                settings["repo_id"], filename)
    return hub.hf_hub_download(repo_id=settings["repo_id"], filename=filename, cache_dir=settings["cache_dir"])


def _load_llama(settings: dict):
    try:
        from llama_cpp import Llama
    except ImportError as exc:
        raise RuntimeError("The embedded local model needs llama-cpp-python: "
                           "pip install -r requirements-local-llm.txt") from exc
    kwargs = {"n_ctx": settings["n_ctx"], "n_gpu_layers": settings["n_gpu_layers"], "verbose": False}
    if settings["n_threads"]:
        kwargs["n_threads"] = settings["n_threads"]
    return Llama(model_path=ensure_model_file(settings), **kwargs)


class EmbeddedEngine:
    """Thread-safe chat on one loaded llama.cpp model (llama.cpp contexts are not re-entrant)."""

    def __init__(self, llama, settings: dict):
        self.llama, self.settings = llama, settings
        self.n_ctx = settings["n_ctx"]
        self.lock = threading.Lock()

    def count_tokens(self, messages: list) -> int:
        text = "\n".join(str(m.get("content") or "") for m in messages)
        try:
            return len(self.llama.tokenize(text.encode("utf-8"), add_bos=False)) + 8 * len(messages)
        except Exception:  # noqa: BLE001 - estimation only
            return len(text) // 3

    def chat(self, messages: list, max_tokens: int, temperature: float = 0.1,
             response_format: dict | None = None) -> tuple[str, str | None, dict | None]:
        """(text, finish_reason, usage). The output budget is capped to what the context still holds."""
        with self.lock:
            prompt_tokens = self.count_tokens(messages)
            room = self.n_ctx - prompt_tokens - _RESERVED_TOKENS
            if room < _MIN_OUTPUT_TOKENS:
                raise RuntimeError(
                    f"Local model prompt is about {prompt_tokens} tokens for a {self.n_ctx}-token context: raise "
                    "MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX or lower MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS")
            kwargs = {"messages": messages, "max_tokens": min(int(max_tokens), room), "temperature": temperature}
            if response_format:
                kwargs["response_format"] = response_format
            started = time.monotonic()
            try:
                result = self.llama.create_chat_completion(**kwargs)
            except ValueError as exc:
                if "context" in str(exc).lower():
                    raise RuntimeError(f"Local model context exceeded ({exc}); raise "
                                       "MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX or lower "
                                       "MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS") from exc
                raise
        choice = (result.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = result.get("usage")
        logger.info("Local model (embedded) done elapsed=%.1fs finish=%s usage=%s",
                    time.monotonic() - started, choice.get("finish_reason"), usage)
        return text, choice.get("finish_reason"), usage


def get_engine(config: dict | None = None, loader=None) -> EmbeddedEngine:
    """Shared engine for these settings: loaded on first use, then reused by reports and the agent."""
    settings = embedded_settings(config)
    key = (settings.get("path") or settings["model"], settings["n_ctx"], settings["n_gpu_layers"],
           settings["n_threads"])
    with _ENGINES_LOCK:
        engine = _ENGINES.get(key)
        if engine is None:
            started = time.monotonic()
            logger.info("Loading local model %s n_ctx=%d n_gpu_layers=%d", settings["model"], settings["n_ctx"],
                        settings["n_gpu_layers"])
            engine = EmbeddedEngine((loader or _load_llama)(settings), settings)
            _ENGINES[key] = engine
            logger.info("Local model loaded in %.1fs", time.monotonic() - started)
    return engine
