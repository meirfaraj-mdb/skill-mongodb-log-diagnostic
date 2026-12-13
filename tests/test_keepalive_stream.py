"""Keep-alive events on the ADK response stream (google_adk_agent/keepalive.py) and their client display."""
import asyncio
import contextvars
import io
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import importlib.util  # noqa: E402

# Loaded from its file: importing the google_adk_agent package builds the whole agent (Google auth, ADK).
_SPEC = importlib.util.spec_from_file_location("adk_keepalive_under_test", ROOT / "google_adk_agent/keepalive.py")
keepalive = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(keepalive)
LOGGER = "adk_keepalive_under_test"

VAR = contextvars.ContextVar("span", default=None)


def collect(agen):
    async def run():
        return [item async for item in agen]
    return asyncio.run(run())


class KeepAliveStreamTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS",
                                                     "MONGODB_LOG_DIAG_ADK_KEEPALIVE_TEXT")}

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_keepalives_fill_a_silent_tool_call(self):
        async def agent():
            yield "function_call"
            await asyncio.sleep(0.35)  # the stage tool: no event
            yield "function_response"
            yield "final"

        with patch.object(keepalive, "status", lambda: {"stages": ["report(...)"], "step": "cluster_summary.model_call"}), \
                self.assertLogs(LOGGER, level="INFO") as logs:
            out = collect(keepalive.keepalive_stream(agent(), lambda meta: ("ping", meta), 0.1, "inv-1"))
        kinds = [x if isinstance(x, str) else x[0] for x in out]
        self.assertEqual(kinds[0], "function_call")
        self.assertEqual(kinds[-2:], ["function_response", "final"])
        pings = [x[1] for x in out if not isinstance(x, str)]
        self.assertGreaterEqual(len(pings), 2)
        self.assertEqual([p["n"] for p in pings], list(range(1, len(pings) + 1)))
        self.assertEqual(pings[0]["step"], "cluster_summary.model_call")
        self.assertIn("ADK keepalive sent invocation=inv-1 n=1", "\n".join(logs.output))

    def test_lockstep_next_item_waits_for_the_consumer(self):
        produced, consumed = [], []

        async def agent():
            for i in range(3):
                produced.append(i)
                yield i

        async def run():
            async for item in keepalive.keepalive_stream(agent(), lambda meta: None, 5, "inv"):
                # The runner stores the event in the session here; the agent must not have moved on.
                self.assertEqual(produced[-1], item)
                await asyncio.sleep(0.05)
                consumed.append(item)
        asyncio.run(run())
        self.assertEqual(consumed, [0, 1, 2])

    def test_agent_runs_in_one_context(self):
        seen = []

        async def agent():
            token = VAR.set("span")
            yield 1
            await asyncio.sleep(0.15)
            seen.append(VAR.get())
            VAR.reset(token)  # would raise ValueError if resumed in another Context
            yield 2

        out = collect(keepalive.keepalive_stream(agent(), lambda meta: "ping", 0.05, "inv"))
        self.assertEqual([x for x in out if x != "ping"], [1, 2])
        self.assertEqual(seen, ["span"])

    def test_error_is_raised_to_the_runner(self):
        async def agent():
            yield 1
            raise RuntimeError("model failed")

        with self.assertRaisesRegex(RuntimeError, "model failed"):
            collect(keepalive.keepalive_stream(agent(), lambda meta: None, 5, "inv"))

    def test_closed_stream_is_logged_and_the_agent_cancelled(self):
        cancelled = []

        async def agent():
            yield "function_call"
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            yield "never"

        async def run():
            stream = keepalive.keepalive_stream(agent(), lambda meta: "ping", 0.05, "inv-9")
            items = [await stream.__anext__(), await stream.__anext__()]
            await stream.aclose()  # the platform ended the request
            return items

        with self.assertLogs(LOGGER, level="WARNING") as logs:
            items = asyncio.run(run())
        self.assertEqual(items, ["function_call", "ping"])
        self.assertEqual(cancelled, [True])
        text = "\n".join(logs.output)
        self.assertIn("ADK response stream closed before the agent finished invocation=inv-9", text)
        self.assertIn("keepalives_sent=1", text)

    def test_disabled_is_a_passthrough(self):
        async def agent():
            yield 1
            await asyncio.sleep(0.1)
            yield 2

        self.assertEqual(collect(keepalive.keepalive_stream(agent(), lambda meta: "ping", 0, "inv")), [1, 2])

    def test_interval_setting(self):
        os.environ.pop("MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS", None)
        self.assertEqual(keepalive.keepalive_seconds(), 30.0)
        for raw, value in (("0", 0.0), ("1", 5.0), ("45", 45.0), ("x", 30.0), ("-3", 0.0)):
            os.environ["MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS"] = raw
            self.assertEqual(keepalive.keepalive_seconds(), value, raw)

    def test_agent_class_wraps_the_llm_agent_stream(self):
        class FakeLlmAgent:
            def __init__(self, **kwargs):
                self.name = kwargs["name"]

            async def _run_async_impl(self, ctx):
                yield "call"
                await asyncio.sleep(0.2)
                yield "result"

        os.environ["MONGODB_LOG_DIAG_ADK_KEEPALIVE_SECONDS"] = "5"
        cls = keepalive.keepalive_agent_class(FakeLlmAgent)
        self.assertTrue(issubclass(cls, FakeLlmAgent))
        agent = cls(name="mongodb_log_diagnostic")
        ctx = types.SimpleNamespace(invocation_id="inv", branch=None)
        with patch.object(keepalive, "keepalive_seconds", lambda: 0.05), \
                patch.object(keepalive, "keepalive_event", lambda author, c, meta: (author, meta["n"])):
            out = collect(agent._run_async_impl(ctx))
        self.assertEqual(out[0], "call")
        self.assertEqual(out[-1], "result")
        self.assertIn(("mongodb_log_diagnostic", 1), out)
        stand_in = lambda **kw: kw  # noqa: E731 - test stand-ins are not classes
        self.assertIs(keepalive.keepalive_agent_class(stand_in), stand_in)


class ClientDisplayTests(unittest.TestCase):
    def test_keepalive_event_is_described(self):
        import stream_agent_engine as client
        event = {"partial": True, "custom_metadata": {"mongodb_log_diag_keepalive": {
            "n": 4, "request_elapsed_s": 120, "stages": ["cluster-summary(log_date=2026-11-05 elapsed_s=118)"],
            "step": "report_finish.pdf"}}}
        self.assertEqual(client.describe_event(event), [(
            "keepalive", "keepalive n=4 request_elapsed_s=120 stages=[cluster-summary(log_date=2026-11-05 "
                         "elapsed_s=118)] step=report_finish.pdf")])

    def test_failure_reports_time_since_last_event(self):
        import stream_agent_engine as client

        class Remote:
            def stream_query(self, **kwargs):
                yield {"custom_metadata": {"mongodb_log_diag_keepalive": {"n": 1, "request_elapsed_s": 30}}}
                raise RuntimeError("400 DEADLINE_EXCEEDED")

        args = types.SimpleNamespace(user_id="u", token_streaming=False, raw=False)
        err = io.StringIO()
        with patch("sys.stderr", err), patch("sys.stdout", io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, "DEADLINE_EXCEEDED"):
            client._stream(Remote(), args, "s", "run")
        text = err.getvalue()
        self.assertIn("· keepalive n=1 request_elapsed_s=30", text)
        self.assertRegex(text, r"stream failed after \d+s, last event \d+s ago: RuntimeError: 400 DEADLINE_EXCEEDED")


if __name__ == "__main__":
    unittest.main()
