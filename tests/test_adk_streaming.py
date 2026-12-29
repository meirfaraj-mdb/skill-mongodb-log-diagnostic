"""Offline tests for the streaming-friendly ADK agent; never contact Vertex or Atlas."""
import asyncio
import importlib
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

ENV_KEYS = ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
            "MONGODB_LOG_DIAG_ADK_MODEL", "MONGODB_LOG_DIAG_VERTEX_PROJECT",
            "MONGODB_LOG_DIAG_ADK_STAGEWISE", "MONGODB_LOG_DIAG_INPUT_MODE",
            "MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY", "MONGODB_LOG_DIAG_CLUSTER_SUMMARY")


class StreamingAgentTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["MONGODB_LOG_DIAG_ADK_MODEL"] = "gemini-2.5-flash"
        os.environ["MONGODB_LOG_DIAG_VERTEX_PROJECT"] = "p"
        for key in ("MONGODB_LOG_DIAG_ADK_STAGEWISE", "MONGODB_LOG_DIAG_INPUT_MODE",
                    "MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY", "MONGODB_LOG_DIAG_CLUSTER_SUMMARY"):
            os.environ.pop(key, None)
        self.calls = []
        self.delay = 0.0
        self.fail = None

        def run_pipeline(event):
            self.calls.append({**event, "thread": threading.current_thread().name})
            time.sleep(self.delay)
            if self.fail:
                raise self.fail
            return {"stage": event["stage"], "log_date": event["log_date"] or "2026-11-30"}

        handler = types.ModuleType("agent.handler")
        handler.run_pipeline = run_pipeline
        agent_pkg = types.ModuleType("agent")
        agent_pkg.__path__ = []
        runtime = types.ModuleType("google_adk_agent.runtime")
        runtime.configure_gcp_runtime = lambda: None
        agents = types.ModuleType("google.adk.agents")
        agents.LlmAgent = lambda **kwargs: kwargs
        self.modules = patch.dict(sys.modules, {
            "agent": agent_pkg, "agent.handler": handler,
            "google_adk_agent.runtime": runtime,
            "google": types.ModuleType("google"), "google.adk": types.ModuleType("google.adk"),
            "google.adk.agents": agents})
        self.modules.start()
        sys.modules.pop("google_adk_agent.agent", None)

    def tearDown(self):
        sys.modules.pop("google_adk_agent.agent", None)
        self.modules.stop()
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def load(self):
        return importlib.import_module("google_adk_agent.agent")

    def test_default_is_stagewise_with_async_stage_tool(self):
        module = self.load()
        tools = module.root_agent["tools"]
        self.assertEqual([t.__name__ for t in tools], ["run_diagnostic_stage", "track_issue"])
        self.assertTrue(asyncio.iscoroutinefunction(tools[0]))
        instruction = module.root_agent["instruction"]
        order = [instruction.index(s) for s in ("download, extract, observability, report",)]
        self.assertTrue(order)
        self.assertIn("log_date returned by download", instruction)

    def test_existing_bucket_instruction_skips_download_and_observability(self):
        os.environ["MONGODB_LOG_DIAG_INPUT_MODE"] = "existing_bucket"
        instruction = self.load().root_agent["instruction"]
        self.assertIn("extract, then report", instruction)
        self.assertIn("Never run download or observability", instruction)

    def test_legacy_switch_restores_single_call_tools(self):
        os.environ["MONGODB_LOG_DIAG_ADK_STAGEWISE"] = "false"
        module = self.load()
        names = [t.__name__ for t in module.root_agent["tools"]]
        self.assertEqual(names, ["run_daily_diagnostics", "run_existing_bucket_diagnostics",
                                 "run_diagnostic_stage", "track_issue"])
        self.assertTrue(all(asyncio.iscoroutinefunction(t) for t in module.root_agent["tools"]))
        self.assertIn("call run_daily_diagnostics", module.root_agent["instruction"])

    def test_stage_runs_off_event_loop_and_returns_receipt(self):
        module = self.load()
        self.delay = 0.3

        async def scenario():
            ticks = 0
            task = asyncio.create_task(module.run_diagnostic_stage("extract", "2026-11-29"))
            while not task.done():
                ticks += 1
                await asyncio.sleep(0.02)
            return ticks, await task

        ticks, receipt = asyncio.run(scenario())
        self.assertGreater(ticks, 5, "event loop was blocked while the stage ran")
        self.assertNotEqual(self.calls[0]["thread"], threading.main_thread().name)
        self.assertEqual(receipt["stage"], "extract")
        self.assertEqual(receipt["log_date"], "2026-11-29")
        self.assertEqual(receipt["status"], "completed")
        self.assertGreaterEqual(receipt["elapsed_seconds"], 0.2)

    def test_tool_context_is_hidden_from_the_model_and_gives_the_request_id(self):
        import inspect
        module = self.load()
        for tool in module.root_agent["tools"]:
            # ADK injects a parameter named tool_context and leaves it out of the function declaration.
            self.assertIn("tool_context", inspect.signature(tool).parameters)
        ctx = types.SimpleNamespace(invocation_id="e-42")
        with self.assertLogs("google_adk_agent.agent", level="INFO") as logs:
            asyncio.run(module.run_diagnostic_stage("extract", "2026-11-29", tool_context=ctx))
        self.assertTrue(any("request=e-42" in line for line in logs.output), logs.output)
        self.assertIsNone(module._invocation_id(None))
        legacy = types.SimpleNamespace(_invocation_context=types.SimpleNamespace(invocation_id="e-7"))
        self.assertEqual(module._invocation_id(legacy), "e-7")

    def test_pipeline_event_unchanged(self):
        module = self.load()
        asyncio.run(module.run_diagnostic_stage("observability", None, skip_existing=False))
        call = self.calls[0]
        self.assertEqual(call["stage"], "observability")
        self.assertIsNone(call["log_date"])
        self.assertFalse(call["skip_existing"])
        self.assertTrue(call["force_reextract"])
        self.assertTrue(call["refresh_observability"])
        asyncio.run(module.run_daily_diagnostics())
        self.assertEqual(self.calls[1]["stage"], "all")

    def test_cluster_summary_is_its_own_stage_by_default(self):
        module = self.load()
        instruction = module.root_agent["instruction"]
        self.assertIn("download, extract, observability, report, cluster-summary", instruction)
        self.assertIn("call run_diagnostic_stage 5 times", instruction)
        self.assertIn("re-run alone", instruction)
        asyncio.run(module.run_diagnostic_stage("report", "2026-11-30"))
        self.assertTrue(self.calls[-1]["defer_cluster_summary"])
        asyncio.run(module.run_diagnostic_stage("cluster-summary", "2026-11-30"))
        self.assertEqual(self.calls[-1]["stage"], "cluster-summary")
        self.assertFalse(self.calls[-1]["force_report"])
        self.assertNotIn("force_reextract", self.calls[-1])
        asyncio.run(module.run_diagnostic_stage("cluster-summary", "2026-11-30", skip_existing=False))
        self.assertTrue(self.calls[-1]["force_report"])
        asyncio.run(module.run_diagnostic_stage("extract", "2026-11-30"))
        self.assertNotIn("defer_cluster_summary", self.calls[-1])

    def test_existing_bucket_sequence_ends_with_cluster_summary(self):
        os.environ["MONGODB_LOG_DIAG_INPUT_MODE"] = "existing_bucket"
        self.assertIn("extract, then report, then cluster-summary", self.load().root_agent["instruction"])

    def test_split_off_or_summary_disabled_keeps_one_report_request(self):
        for key in ("MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY", "MONGODB_LOG_DIAG_CLUSTER_SUMMARY"):
            with self.subTest(key=key):
                os.environ[key] = "false"
                sys.modules.pop("google_adk_agent.agent", None)
                module = self.load()
                instruction = module.root_agent["instruction"]
                self.assertNotIn("cluster-summary", instruction)
                self.assertIn("call run_diagnostic_stage 4 times", instruction)
                asyncio.run(module.run_diagnostic_stage("report", "2026-11-30"))
                self.assertNotIn("defer_cluster_summary", self.calls[-1])
                os.environ.pop(key)

    def test_failure_is_returned_as_result(self):
        module = self.load()
        self.fail = RuntimeError("boom " + "x" * 800)
        receipt = asyncio.run(module.run_diagnostic_stage("report", "2026-11-30"))
        self.assertEqual(receipt["status"], "failed")
        self.assertTrue(receipt["error"].startswith("RuntimeError: boom"))
        self.assertLessEqual(len(receipt["error"]), 520)


class DescribeEventTests(unittest.TestCase):
    def setUp(self):
        self.describe = importlib.import_module("stream_agent_engine").describe_event

    def test_call_result_text_and_partial(self):
        call = {"content": {"parts": [{"function_call": {"name": "run_diagnostic_stage",
                                                          "args": {"stage": "download"}}}]}}
        self.assertEqual(self.describe(call), [("call", 'run_diagnostic_stage {"stage": "download"}')])
        result = {"content": {"parts": [{"function_response": {"name": "run_diagnostic_stage", "response": {
            "stage": "download", "status": "completed", "elapsed_seconds": 12.5}}}]}}
        self.assertEqual(self.describe(result), [("result", "run_diagnostic_stage download completed (12.5s)")])
        self.assertEqual(self.describe({"partial": True, "content": {"parts": [{"text": "Sta"}]}}),
                         [("partial", "Sta")])
        self.assertEqual(self.describe('{"content": {"parts": [{"text": "done"}]}}'), [("text", "done")])

    def test_failed_result_and_error_event(self):
        result = {"content": {"parts": [{"function_response": {"name": "run_diagnostic_stage", "response": {
            "stage": "report", "status": "failed", "error": "RuntimeError: x"}}}]}}
        self.assertEqual(self.describe(result), [("result", "run_diagnostic_stage report failed - RuntimeError: x")])
        self.assertEqual(self.describe({"error_code": "MALFORMED"}), [("error", "MALFORMED")])


class OneRequestPerStageTests(unittest.TestCase):
    """scripts/stream_agent_engine.py --one-request-per-stage: one stream_query per stage, same session."""

    def run_client(self, outcomes, *extra):
        client = importlib.import_module("stream_agent_engine")
        sent = []

        class Remote:
            def create_session(self, user_id):
                return {"id": "s-1"}

            def stream_query(self, **kwargs):
                sent.append(kwargs)
                stage = kwargs["message"].split("stage ")[1].split(" ")[0]
                status = outcomes.get(stage, "completed")
                if status is None:
                    return iter([])  # the request ended before the tool result
                return iter([{"content": {"parts": [{"function_response": {
                    "name": "run_diagnostic_stage", "response": {"stage": stage, "status": status}}}]}}])

        vertexai = types.ModuleType("vertexai")
        vertexai.init = lambda **kw: None
        engines = types.ModuleType("vertexai.agent_engines")
        engines.get = lambda name: Remote()
        vertexai.agent_engines = engines
        argv = ["--project", "p", "--region", "r", "--engine-id", "e", "--one-request-per-stage", "2026-11-30",
                *extra]
        with patch.dict(sys.modules, {"vertexai": vertexai, "vertexai.agent_engines": engines}), \
                patch("sys.stdout"), patch("sys.stderr"):
            code = client.main(argv)
        return code, sent

    def test_each_stage_is_its_own_request_in_one_session(self):
        code, sent = self.run_client({})
        self.assertEqual(code, 0)
        self.assertEqual([m["message"].split("stage ")[1].split(" ")[0] for m in sent],
                         ["extract", "report", "cluster-summary"])
        self.assertEqual({m["session_id"] for m in sent}, {"s-1"})
        self.assertIn("2026-11-30", sent[-1]["message"])

    def test_stops_on_failure_or_missing_result(self):
        self.assertEqual(len(self.run_client({"report": "failed"})[1]), 2)
        self.assertEqual(len(self.run_client({"extract": "failed"})[1]), 3)  # extract failure: continue
        code, sent = self.run_client({"cluster-summary": None}, "--stages", "cluster-summary")
        self.assertEqual((code, len(sent)), (1, 1))


if __name__ == "__main__":
    unittest.main()
