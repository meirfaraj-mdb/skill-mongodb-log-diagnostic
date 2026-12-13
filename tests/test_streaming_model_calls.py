"""Every ADK orchestration model call is streamed (agent/adk_streaming.py); report clients stream too."""
import asyncio
import copy
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import adk_streaming  # noqa: E402


class FakeGemini:
    """Behaves like ADK's Gemini: stream=True yields partial chunks then one complete aggregated response."""

    calls = []

    def __init__(self, model):
        self.model = model

    async def generate_content_async(self, llm_request, stream=False):
        FakeGemini.calls.append(stream)
        if stream:
            for chunk in ("run_", "diagnostic"):
                yield SimpleNamespace(partial=True, text=chunk)
            yield SimpleNamespace(partial=False, text="call run_diagnostic_stage")
        else:
            yield SimpleNamespace(partial=False, text="call run_diagnostic_stage")


def collect(llm, stream):
    async def run():
        return [r async for r in llm.generate_content_async(object(), stream=stream)]
    return asyncio.run(run())


class StreamingWrapperTests(unittest.TestCase):
    def setUp(self):
        FakeGemini.calls = []
        self.saved = os.environ.get("MONGODB_LOG_DIAG_ADK_STREAM")
        os.environ.pop("MONGODB_LOG_DIAG_ADK_STREAM", None)

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("MONGODB_LOG_DIAG_ADK_STREAM", None)
        else:
            os.environ["MONGODB_LOG_DIAG_ADK_STREAM"] = self.saved

    def registry(self):
        return patch.object(adk_streaming, "_resolve", lambda model: FakeGemini)

    def test_non_sse_request_is_streamed_and_returns_only_the_complete_response(self):
        # ADK's default run_config (no SSE) calls stream=False: "Sending out request ... stream: False".
        with self.registry():
            llm = adk_streaming.streaming_model("gemini-3.8-flash")
        self.assertIsInstance(llm, FakeGemini)
        self.assertEqual(type(llm).__name__, "StreamingFakeGemini")
        out = collect(llm, stream=False)
        self.assertEqual(FakeGemini.calls, [True])
        self.assertEqual([r.text for r in out], ["call run_diagnostic_stage"])
        self.assertFalse(out[0].partial)

    def test_sse_request_forwards_every_chunk(self):
        with self.registry():
            llm = adk_streaming.streaming_model("gemini-3.8-flash")
        out = collect(llm, stream=True)
        self.assertEqual(FakeGemini.calls, [True])
        self.assertEqual([r.partial for r in out], [True, True, False])

    def test_disabled_keeps_the_model_name(self):
        os.environ["MONGODB_LOG_DIAG_ADK_STREAM"] = "false"
        with self.registry():
            self.assertEqual(adk_streaming.streaming_model("gemini-3.8-flash"), "gemini-3.8-flash")
        self.assertIs(adk_streaming.streaming_instance(dict, a=1).__class__, dict)

    def test_unresolvable_model_falls_back_with_a_warning(self):
        def resolve(model):
            raise ValueError(f"Model {model} not found.")
        with patch.object(adk_streaming, "_resolve", resolve), \
                self.assertLogs("agent.adk_streaming", level="WARNING") as logs:
            self.assertEqual(adk_streaming.streaming_model("gemini-x"), "gemini-x")
        self.assertIn("streaming wrapper not available", logs.output[0])

    def test_class_is_built_once_and_instances_are_wrapped(self):
        self.assertIs(adk_streaming.streaming_class(FakeGemini), adk_streaming.streaming_class(FakeGemini))
        cls = adk_streaming.streaming_class(FakeGemini)
        self.assertIs(adk_streaming.streaming_class(cls), cls)
        llm = adk_streaming.streaming_instance(FakeGemini, model="ollama_chat/gemma4:12b")
        self.assertIsInstance(llm, cls)
        self.assertIsNone(adk_streaming.streaming_class(lambda **kw: kw))

    def test_closing_early_closes_the_stream(self):
        closed = []

        class Slow(FakeGemini):
            async def generate_content_async(self, llm_request, stream=False):
                try:
                    yield SimpleNamespace(partial=False, text="first")
                    yield SimpleNamespace(partial=False, text="second")
                finally:
                    closed.append(True)

        llm = adk_streaming.streaming_instance(Slow, model="m")

        async def first_only():
            agen = llm.generate_content_async(object())
            first = await agen.__anext__()
            await agen.aclose()
            return first

        self.assertEqual(asyncio.run(first_only()).text, "first")
        self.assertEqual(closed, [True])


class AgentWiringTests(unittest.TestCase):
    def test_google_adk_agent_wraps_the_orchestration_model(self):
        source = (ROOT / "google_adk_agent/agent.py").read_text()
        self.assertIn("model = _streamed(_orchestration_model_from_env())", source)
        self.assertIn("streaming_instance(LiteLlm, **kwargs)", (ROOT / "agent/adk_model.py").read_text())
        self.assertIn('streaming_model("claude-sonnet-5")', (ROOT / "agent/agent.py").read_text())


class AnthropicSdkStreams(unittest.TestCase):
    def test_sdk_path_uses_messages_stream(self):
        from agent.llm import AnthropicLLM
        calls = []
        final = SimpleNamespace(content=[SimpleNamespace(type="text", text="report")], stop_reason="end_turn",
                                usage={})

        class Stream:
            def __enter__(self):
                return SimpleNamespace(get_final_message=lambda: final)

            def __exit__(self, *exc):
                return False

        class Messages:
            def stream(self, **kwargs):
                calls.append(("stream", copy.deepcopy(kwargs)))
                return Stream()

            def create(self, **kwargs):
                calls.append(("create", kwargs))
                raise AssertionError("non-streamed create used")

        llm = AnthropicLLM({"anthropic_model": "claude-test", "report_max_tokens": 100},
                           client=SimpleNamespace(messages=Messages()))
        self.assertEqual(llm.generate("sys", "payload"), "report")
        self.assertEqual([c[0] for c in calls], ["stream"])
        self.assertEqual(calls[0][1]["messages"], [{"role": "user", "content": "payload"}])

    def test_streaming_off_warns(self):
        from agent.llm import VertexLLM

        class Session:
            def post(self, url, json=None, timeout=None, stream=False):
                raise AssertionError("not called")

        with self.assertLogs("mongodb_log_agent", level="WARNING") as logs:
            VertexLLM({"vertex_model": "gemini-2.5-flash", "vertex_project": "p", "vertex_stream": False},
                      session=Session())
        self.assertIn("MONGODB_LOG_DIAG_VERTEX_STREAM=false", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
