"""Local report model (llm_provider=local) and local ADK orchestration model.

Offline: llama.cpp, HTTP, ADK, genai and LiteLLM are stubbed; no model is loaded and no server is contacted.
"""
import importlib
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import embedded_llm  # noqa: E402
from agent import llm  # noqa: E402
from agent import providers  # noqa: E402

_LOCAL_ENV = [k for k in os.environ if k.startswith("MONGODB_LOG_DIAG_LOCAL_LLM_")] + ["LOCAL_LLM_API_KEY"]


class _Resp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self.content = status, body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    def json(self):
        return json.loads(self.content.decode() or "null")


class StubHttp:
    """stream_lines/post stub that records requests and replays scripted answers."""

    def __init__(self, answers, stream=True):
        self.answers, self.calls = list(answers), []
        if not stream:
            del StubHttp.stream_lines  # pragma: no cover - not used

    def stream_lines(self, url, json=None, headers=None):  # noqa: A002
        self.calls.append({"url": url, "json": json, "headers": headers})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, lines, content_type = answer
        if status >= 400:
            return _Resp(status, lines.encode() if isinstance(lines, str) else b""), None
        return _Resp(status, b"", {"Content-Type": content_type}), iter(lines)


class PostOnlyHttp:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def post(self, url, json=None, headers=None):  # noqa: A002
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.answers.pop(0)


def ollama_lines(*chunks, done_reason="stop"):
    out = [json.dumps({"message": {"role": "assistant", "content": c}, "done": False}) for c in chunks]
    out.append(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True,
                           "done_reason": done_reason, "prompt_eval_count": 10, "eval_count": 5}))
    return out


def sse(*payloads):
    lines = []
    for p in payloads:
        lines += ["data: " + (p if isinstance(p, str) else json.dumps(p)), ""]
    return lines


class LocalEnv(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for key in _LOCAL_ENV + ["MONGODB_LOG_DIAG_LLM_BATCH"]:
            os.environ.pop(key, None)

    def tearDown(self):
        self.env.stop()


class ProviderSelection(LocalEnv):
    def test_get_llm_local_defaults_to_embedded_gemma(self):
        with patch("importlib.util.find_spec", return_value=object()):
            model = providers.get_llm({"llm_provider": "local", "cloud": "local"})
        self.assertIsInstance(model, llm.LocalLLM)
        self.assertEqual((model.api, model.model, model.url), ("embedded", embedded_llm.DEFAULT_EMBEDDED_MODEL, None))
        self.assertEqual(model.num_ctx, 65536)
        self.assertFalse(model.batch)

    def test_embedded_without_llama_cpp_explains_install(self):
        with patch("importlib.util.find_spec", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "requirements-local-llm.txt"):
            providers.get_llm({"llm_provider": "local"})

    def test_ollama_api_defaults(self):
        model = providers.get_llm({"llm_provider": "local", "local_llm_api": "ollama"})
        self.assertEqual((model.api, model.model, model.url),
                         ("ollama", "gemma4:12b", "http://localhost:11434/api/chat"))

    def test_local_is_allowed_on_every_cloud(self):
        for cloud in ("aws", "gcp", "local"):
            self.assertIsInstance(providers.get_llm({"llm_provider": "local", "local_llm_api": "ollama",
                                                     "cloud": cloud}), llm.LocalLLM)

    def test_existing_providers_and_error_unchanged(self):
        with self.assertRaisesRegex(ValueError, "claude_cli is for locally executed runs only"):
            providers.get_llm({"llm_provider": "claude_cli", "cloud": "gcp"})
        with self.assertRaisesRegex(ValueError, "Unknown or missing llm_provider"):
            providers.get_llm({"llm_provider": "nope"})

    def test_env_settings_are_parsed(self):
        os.environ.update({"MONGODB_LOG_DIAG_LOCAL_LLM_API": "openai",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_BASE_URL": "http://192.168.1.20:8000/v1",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_MODEL": "google/gemma-4-12b-it",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX": "32768",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_TIMEOUT_SECONDS": "600",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_STREAM": "false"})
        cfg = providers._env_config()
        self.assertEqual(cfg["local_llm_num_ctx"], 32768)
        self.assertIs(cfg["local_llm_stream"], False)
        model = llm.LocalLLM({**cfg, "llm_provider": "local"})
        self.assertEqual(model.url, "http://192.168.1.20:8000/v1/chat/completions")
        self.assertEqual((model.model, model.timeout, model.stream), ("google/gemma-4-12b-it", 600, False))

    def test_batch_request_falls_back_to_on_demand(self):
        with self.assertLogs("mongodb_log_agent", "WARNING") as logs:
            model = llm.LocalLLM({"llm_batch": True, "local_llm_api": "ollama"})
        self.assertFalse(model.batch)
        self.assertIn("not supported for local", "\n".join(logs.output))


class BaseUrlValidation(unittest.TestCase):
    def test_accepted(self):
        for url in ("http://localhost:11434", "http://127.0.0.1:11434/", "http://10.0.0.5:11434",
                    "http://gpu-box.local:11434", "http://host.docker.internal:11434",
                    "https://llm.example.com/ollama"):
            with self.subTest(url=url):
                self.assertEqual(llm.resolve_local_llm_base_url(url, "ollama"), url.rstrip("/"))

    def test_rejected(self):
        for url in ("http://llm.example.com:11434", "ftp://localhost", "localhost:11434",
                    "http://user:pw@localhost:11434", "http://localhost:11434?x=1", "https://h.example.com/#f"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                llm.resolve_local_llm_base_url(url, "ollama")

    def test_ollama_endpoint_url_is_normalised(self):
        self.assertEqual(llm.LocalLLM({"local_llm_api": "ollama",
                                       "local_llm_base_url": "http://localhost:11434/api/chat"}).url,
                         "http://localhost:11434/api/chat")


OLLAMA = {"local_llm_api": "ollama"}


class OllamaGeneration(LocalEnv):
    def test_stream_with_continuation_and_request_shape(self):
        http = StubHttp([(200, ollama_lines("# Rep", "ort"), "application/x-ndjson"),
                         (200, ollama_lines(" end"), "application/x-ndjson")])
        http.answers[0] = (200, ollama_lines("# Rep", "ort", done_reason="length"), "application/x-ndjson")
        model = llm.LocalLLM({**OLLAMA, "report_max_tokens": 1000}, http_client=http)
        self.assertEqual(model.generate("SYSTEM", "USER"), "# Report end")
        first, second = http.calls
        self.assertEqual(first["url"], "http://localhost:11434/api/chat")
        self.assertEqual(first["json"]["messages"], [{"role": "system", "content": "SYSTEM"},
                                                     {"role": "user", "content": "USER"}])
        self.assertEqual(first["json"]["options"]["num_ctx"], 65536)
        self.assertEqual(first["json"]["options"]["num_predict"], 1000)
        self.assertTrue(first["json"]["stream"])
        self.assertNotIn("authorization", first["headers"])
        self.assertEqual(second["json"]["messages"][-2:], [{"role": "assistant", "content": "# Report"},
                                                           {"role": "user", "content": llm.CONTINUE}])

    def test_truncated_stream_is_retried_then_reported(self):
        cut = ollama_lines("partial")[:-1]
        http = StubHttp([(200, cut, "application/x-ndjson")] * 3)
        model = llm.LocalLLM(OLLAMA, http_client=http, sleep=lambda s: None)
        with self.assertRaisesRegex(RuntimeError, "failed .ConnectionError"):
            model.generate("S", "U")
        self.assertEqual(len(http.calls), 3)

    def test_server_down_hint(self):
        http = StubHttp([ConnectionRefusedError()] * 3)
        with self.assertRaisesRegex(RuntimeError, "ollama serve"):
            llm.LocalLLM(OLLAMA, http_client=http, sleep=lambda s: None).generate("S", "U")

    def test_missing_model_hint(self):
        http = StubHttp([(404, json.dumps({"error": "model 'gemma4:12b' not found"}), "")])
        with self.assertRaisesRegex(RuntimeError, r"ollama pull gemma4:12b"):
            llm.LocalLLM(OLLAMA, http_client=http).generate("S", "U")

    def test_think_block_is_removed_and_empty_answer_raises(self):
        http = StubHttp([(200, ollama_lines("<think>plan</think>\n# Report"), "application/x-ndjson"),
                         (200, ollama_lines(""), "application/x-ndjson")])
        model = llm.LocalLLM(OLLAMA, http_client=http)
        self.assertEqual(model.generate("S", "U"), "# Report")
        with self.assertRaisesRegex(RuntimeError, "no report text"):
            model.generate("S", "U")

    def test_generate_many_reports_errors_per_request(self):
        http = StubHttp([(200, ollama_lines("ok"), "application/x-ndjson"), ConnectionResetError(),
                         ConnectionResetError(), ConnectionResetError()])
        out = llm.LocalLLM(OLLAMA, http_client=http, sleep=lambda s: None).generate_many("S", ["a", "b"])
        self.assertEqual(out[0], "ok")
        self.assertIsInstance(out[1], RuntimeError)

    def test_small_context_warning(self):
        http = StubHttp([(200, ollama_lines("ok"), "application/x-ndjson")])
        with self.assertLogs("mongodb_log_agent", "WARNING") as logs:
            llm.LocalLLM({**OLLAMA, "local_llm_num_ctx": 8192}, http_client=http).generate("S" * 60000, "U")
        self.assertIn("MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX", "\n".join(logs.output))


class OpenAICompatibleGeneration(LocalEnv):
    def test_sse_stream_with_bearer_token(self):
        os.environ["LOCAL_LLM_API_KEY"] = "sk-local"
        http = StubHttp([(200, sse({"choices": [{"delta": {"content": "# A"}}]},
                                   {"choices": [{"delta": {"content": "B"}, "finish_reason": "stop"}]},
                                   "[DONE]"), "text/event-stream")])
        model = llm.LocalLLM({"local_llm_api": "openai", "local_llm_model": "gemma-4"}, http_client=http)
        self.assertEqual(model.generate("S", "U"), "# AB")
        call = http.calls[0]
        self.assertEqual(call["url"], "http://localhost:8000/v1/chat/completions")
        self.assertEqual(call["headers"]["authorization"], "Bearer sk-local")
        self.assertEqual(call["json"]["max_tokens"], llm.DEFAULT_REPORT_MAX_TOKENS)
        self.assertNotIn("options", call["json"])

    def test_non_streaming_post_with_length_continuation(self):
        answers = [_Resp(200, json.dumps({"choices": [{"message": {"content": "one "}, "finish_reason": "length"}]}).encode()),
                   _Resp(200, json.dumps({"choices": [{"message": {"content": "two"}, "finish_reason": "stop"}]}).encode())]
        http = PostOnlyHttp(answers)
        model = llm.LocalLLM({"local_llm_api": "openai", "local_llm_base_url": "https://llm.example.com/v1"},
                             http_client=http)
        self.assertFalse(model.stream)
        self.assertEqual(model.generate("S", "U"), "one two")
        self.assertFalse(http.calls[0]["json"]["stream"])

    def test_sse_without_finish_reason_is_cut(self):
        http = StubHttp([(200, sse({"choices": [{"delta": {"content": "x"}}]}), "text/event-stream")] * 3)
        with self.assertRaises(RuntimeError):
            llm.LocalLLM({"local_llm_api": "openai"}, http_client=http, sleep=lambda s: None).generate("S", "U")

    def test_invalid_api(self):
        with self.assertRaisesRegex(ValueError, "embedded, ollama or openai"):
            llm.LocalLLM({"local_llm_api": "grpc"})


def fake_adk_modules():
    """Minimal google.adk / google.genai stand-ins (pydantic-free) for the embedded ADK model."""
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update({k: None for k in self._fields}, **kw)

    class Content(_Obj):
        _fields = ("role", "parts")

    class Part(_Obj):
        _fields = ("text", "thought", "function_call", "function_response")

    class FunctionCall(_Obj):
        _fields = ("id", "name", "args")

    class FunctionResponse(_Obj):
        _fields = ("id", "name", "response")

    class BaseLlm:
        def __init__(self, **kw):
            self.model = kw.get("model", getattr(type(self), "model", None))

    class LlmResponse(_Obj):
        _fields = ("content", "partial", "turn_complete", "error_code", "error_message")

    genai = types.ModuleType("google.genai")
    genai_types = types.ModuleType("google.genai.types")
    for cls in (Content, Part, FunctionCall, FunctionResponse):
        setattr(genai_types, cls.__name__, cls)
    genai.types = genai_types
    base = types.ModuleType("google.adk.models.base_llm"); base.BaseLlm = BaseLlm
    req = types.ModuleType("google.adk.models.llm_request"); req.LlmRequest = object
    resp = types.ModuleType("google.adk.models.llm_response"); resp.LlmResponse = LlmResponse
    agents = types.ModuleType("google.adk.agents"); agents.LlmAgent = lambda **kwargs: kwargs
    lite = types.ModuleType("google.adk.models.lite_llm"); lite.LiteLlm = lambda **kwargs: {"lite_llm": kwargs}
    models = types.ModuleType("google.adk.models"); models.__path__ = []
    adk = types.ModuleType("google.adk"); adk.__path__ = []
    google = types.ModuleType("google"); google.__path__ = []
    return {"google": google, "google.adk": adk, "google.adk.agents": agents, "google.adk.models": models,
            "google.adk.models.base_llm": base, "google.adk.models.llm_request": req,
            "google.adk.models.llm_response": resp, "google.adk.models.lite_llm": lite,
            "google.genai": genai, "google.genai.types": genai_types}


class FakeLlama:
    """llama_cpp.Llama stand-in: scripted chat answers, whitespace tokenizer."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def tokenize(self, data, add_bos=False):
        return data.split()

    def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        text, finish = self.answers.pop(0)
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


class EmbeddedEngineTests(LocalEnv):
    def setUp(self):
        super().setUp()
        embedded_llm._ENGINES.clear()
        self.addCleanup(embedded_llm._ENGINES.clear)

    def test_settings_path_and_hf(self):
        self.assertEqual(embedded_llm.embedded_settings({})["repo_id"], "bartowski/gemma-4-12B-it-GGUF")
        with self.assertRaisesRegex(ValueError, "not found"):
            embedded_llm.embedded_settings({"local_llm_model": "/nope/model.gguf"})
        with self.assertRaisesRegex(ValueError, "huggingface-repo"):
            embedded_llm.embedded_settings({"local_llm_model": "gemma4:12b"})
        with self.assertRaisesRegex(ValueError, "at least 4096"):
            embedded_llm.embedded_settings({"local_llm_num_ctx": 1024})

    def test_report_generation_continues_and_engine_is_shared(self):
        fake = FakeLlama([("<think>x</think># Rep", "length"), ("ort", "stop"), ("# Two", "stop")])
        loads = []
        loader = lambda settings: loads.append(settings) or fake  # noqa: E731
        engine = embedded_llm.get_engine({}, loader=loader)
        self.assertIs(embedded_llm.get_engine({}, loader=loader), engine)  # loaded once
        model = llm.LocalLLM({"report_max_tokens": 1000}, engine=engine)
        self.assertEqual(model.generate("SYSTEM", "USER"), "# Report")
        self.assertEqual(model.generate_many("S", ["u"]), ["# Two"])
        self.assertEqual(len(loads), 1)
        first, second = fake.calls[:2]
        self.assertEqual(first["messages"][0], {"role": "system", "content": "SYSTEM"})
        self.assertEqual(first["max_tokens"], 1000)
        self.assertEqual(second["messages"][-1], {"role": "user", "content": llm.CONTINUE})

    def test_output_budget_capped_to_context_and_overflow_explained(self):
        fake = FakeLlama([("ok", "stop")])
        engine = embedded_llm.EmbeddedEngine(fake, {"n_ctx": 5000})
        engine.chat([{"role": "user", "content": "w " * 1000}], max_tokens=32000)
        self.assertEqual(fake.calls[0]["max_tokens"], 5000 - 1008 - 64)
        with self.assertRaisesRegex(RuntimeError, "LOCAL_LLM_NUM_CTX"):
            engine.chat([{"role": "user", "content": "w " * 4800}], max_tokens=100)

    def test_hf_download_resolves_glob(self):
        hub = types.SimpleNamespace(list_repo_files=lambda repo: ["a-Q8_0.gguf", "a-Q4_K_M.gguf", "README.md"],
                                    hf_hub_download=lambda repo_id, filename, cache_dir: f"/cache/{filename}")
        settings = embedded_llm.embedded_settings({"local_llm_model": "org/repo:*Q4_K_M.gguf"})
        self.assertEqual(embedded_llm.ensure_model_file(settings, hub=hub), "/cache/a-Q4_K_M.gguf")
        with self.assertRaisesRegex(ValueError, "matches 2 files"):
            embedded_llm.ensure_model_file(embedded_llm.embedded_settings({"local_llm_model": "org/repo:*.gguf"}),
                                           hub=hub)


class AdkLocalModel(unittest.TestCase):
    """google_adk_agent with MONGODB_LOG_DIAG_ADK_PROVIDER=local (fake ADK, genai and llama.cpp)."""

    KEYS = ("MONGODB_LOG_DIAG_ADK_PROVIDER", "MONGODB_LOG_DIAG_ADK_MODEL", "MONGODB_LOG_DIAG_ADK_LOCAL_BASE_URL",
            "MONGODB_LOG_DIAG_LLM_PROVIDER", "MONGODB_LOG_DIAG_LOCAL_LLM_API", "MONGODB_LOG_DIAG_LOCAL_LLM_BASE_URL",
            "MONGODB_LOG_DIAG_LOCAL_LLM_MODEL", "OLLAMA_API_BASE", "GOOGLE_GENAI_USE_VERTEXAI", "LOCAL_LLM_API_KEY")

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)
        self.runtime_calls = []
        runtime = types.ModuleType("google_adk_agent.runtime")
        runtime.configure_gcp_runtime = lambda: self.runtime_calls.append(1)
        self.fakes = fake_adk_modules()
        self.modules = patch.dict(sys.modules, {"google_adk_agent.runtime": runtime, **self.fakes})
        self.modules.start()
        for name in ("google_adk_agent.agent", "agent.adk_embedded"):
            sys.modules.pop(name, None)
        embedded_llm._ENGINES.clear()

    def tearDown(self):
        for name in ("google_adk_agent.agent", "agent.adk_embedded"):
            sys.modules.pop(name, None)
        self.modules.stop()
        embedded_llm._ENGINES.clear()
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def load(self):
        return importlib.import_module("google_adk_agent.agent").root_agent

    def test_default_is_in_process_model_without_server(self):
        os.environ.update({"MONGODB_LOG_DIAG_ADK_PROVIDER": "local", "MONGODB_LOG_DIAG_LLM_PROVIDER": "local"})
        agent = self.load()
        from agent.adk_embedded import EmbeddedAdkLlm
        self.assertIsInstance(agent["model"], EmbeddedAdkLlm)
        self.assertNotIn("OLLAMA_API_BASE", os.environ)
        self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", os.environ)  # no Vertex configuration
        self.assertEqual(self.runtime_calls, [1])
        self.assertEqual([t.__name__ for t in agent["tools"]], ["run_diagnostic_stage", "track_issue"])

    def test_embedded_turns_become_function_calls_and_text(self):
        import asyncio
        from agent import adk_embedded
        gt = self.fakes["google.genai.types"]
        fake = FakeLlama([(json.dumps({"action": "call", "tool": "run_diagnostic_stage",
                                       "args": {"stage": "extract", "log_date": "2026-11-30"}}), "stop"),
                          (json.dumps({"action": "reply", "text": "extract completed"}), "stop")])
        embedded_llm.get_engine(None, loader=lambda s: fake)
        tool = types.SimpleNamespace(name="run_diagnostic_stage", description="Run one stage",
                                     _get_declaration=lambda: None)
        request = types.SimpleNamespace(
            config=types.SimpleNamespace(system_instruction="Operate the workflow."),
            tools_dict={"run_diagnostic_stage": tool},
            contents=[gt.Content(role="user", parts=[gt.Part(text="Run extract for 2026-11-30")])])

        async def turn():
            return [r async for r in adk_embedded.EmbeddedAdkLlm().generate_content_async(request)]

        call = asyncio.run(turn())[0].content.parts[0].function_call
        self.assertEqual((call.name, call.args), ("run_diagnostic_stage", {"stage": "extract", "log_date": "2026-11-30"}))
        sent = fake.calls[0]
        self.assertIn("TOOL PROTOCOL", sent["messages"][0]["content"])
        self.assertEqual(sent["response_format"]["schema"]["properties"]["tool"]["enum"], ["run_diagnostic_stage"])
        request.contents += [gt.Content(role="model", parts=[gt.Part(function_call=call)]),
                             gt.Content(role="user", parts=[gt.Part(function_response=gt.FunctionResponse(
                                 name="run_diagnostic_stage", response={"status": "completed"}))])]
        reply = asyncio.run(turn())[0]
        self.assertEqual(reply.content.parts[0].text, "extract completed")
        roles = [m["role"] for m in fake.calls[1]["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertIn("Tool result for run_diagnostic_stage", fake.calls[1]["messages"][-1]["content"])

    def test_unknown_tool_or_invalid_json_is_text(self):
        from agent import adk_embedded
        self.assertEqual(adk_embedded.parse_turn("not json", ["t"]).parts[0].text, "not json")
        self.assertIsNone(adk_embedded.parse_turn('{"action":"call","tool":"rm"}', ["t"]).parts[0].function_call)

    def test_engine_error_is_an_error_event(self):
        import asyncio
        from agent import adk_embedded
        os.environ["MONGODB_LOG_DIAG_LOCAL_LLM_MODEL"] = "bad"
        request = types.SimpleNamespace(config=None, tools_dict={}, contents=[])

        async def turn():
            return [r async for r in adk_embedded.EmbeddedAdkLlm().generate_content_async(request)]

        self.assertEqual(asyncio.run(turn())[0].error_code, "LOCAL_MODEL_ERROR")

    def test_optional_external_server_via_litellm(self):
        os.environ.update({"MONGODB_LOG_DIAG_ADK_PROVIDER": "local",
                           "MONGODB_LOG_DIAG_ADK_MODEL": "ollama_chat/gemma4:12b"})
        self.assertEqual(self.load()["model"], {"lite_llm": {"model": "ollama_chat/gemma4:12b",
                                                             "api_base": "http://localhost:11434"}})
        self.assertEqual(os.environ["OLLAMA_API_BASE"], "http://localhost:11434")
        sys.modules.pop("google_adk_agent.agent", None)
        os.environ.update({"MONGODB_LOG_DIAG_ADK_MODEL": "openai/gemma-4", "MONGODB_LOG_DIAG_LOCAL_LLM_API": "openai",
                           "MONGODB_LOG_DIAG_LOCAL_LLM_BASE_URL": "http://10.1.2.3:8000/v1"})
        model = self.load()["model"]["lite_llm"]
        self.assertEqual((model["api_base"], model["api_key"]), ("http://10.1.2.3:8000/v1", "local"))

    def test_rejects_bad_local_model_and_provider(self):
        for env in ({"MONGODB_LOG_DIAG_ADK_PROVIDER": "local", "MONGODB_LOG_DIAG_ADK_MODEL": "gemma4"},
                    {"MONGODB_LOG_DIAG_ADK_PROVIDER": "local", "MONGODB_LOG_DIAG_ADK_MODEL": "ollama_chat/g",
                     "MONGODB_LOG_DIAG_ADK_LOCAL_BASE_URL": "http://example.com"},
                    {"MONGODB_LOG_DIAG_ADK_PROVIDER": "bedrock"}):
            with self.subTest(env=env), patch.dict(os.environ, env), self.assertRaises(ValueError):
                self.load()
            sys.modules.pop("google_adk_agent.agent", None)

    def test_vertex_default_still_requires_gemini_and_vertex_reports(self):
        os.environ.update({"MONGODB_LOG_DIAG_ADK_MODEL": "gemini-2.5-flash", "MONGODB_LOG_DIAG_LLM_PROVIDER": "local"})
        with self.assertRaisesRegex(ValueError, "requires MONGODB_LOG_DIAG_LLM_PROVIDER=vertex"):
            self.load()


class AdkRuntimeLocal(unittest.TestCase):
    def test_local_cloud_skips_gcp(self):
        # Load runtime.py alone: importing the package would build the root agent.
        spec = importlib.util.spec_from_file_location("adk_runtime_under_test", ROOT / "google_adk_agent/runtime.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        with patch.dict(os.environ, {"CLOUD_PROVIDER": "local"}, clear=False):
            os.environ.pop("ATLAS_SECRET_ID", None)
            os.environ.pop("GOOGLE_CLOUD_PROJECT", None)
            runtime.configure_gcp_runtime()  # would import google.auth otherwise
            self.assertNotIn("ATLAS_SECRET_ID", os.environ)


if __name__ == "__main__":
    unittest.main()
