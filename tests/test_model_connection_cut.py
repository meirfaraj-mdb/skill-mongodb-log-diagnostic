"""A model call cut by a sleep of the computer or a network change: sent again, one calm line, no traceback."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import handler, llm, report_stage
from tests.test_vertex_streaming import CLAUDE, GEMINI, StreamResponse, StreamSession, claude_events, gemini_events

ROOT = Path(__file__).resolve().parents[1]


def reset():
    return ConnectionResetError(54, "Connection reset by peer")


def cut():
    return StreamResponse(gemini_events("half of a report")[:3] + [reset()])


class CutTest(unittest.TestCase):
    def setUp(self):
        self.waits = []
        p = patch("agent.llm.time.sleep", self.waits.append)
        p.start()
        self.addCleanup(p.stop)

    def model(self, *responses, config=GEMINI):
        self.session = StreamSession(responses)
        return llm.VertexLLM(config, session=self.session)

    def test_sent_again_with_one_line_and_the_whole_answer(self):
        with self.assertLogs("mongodb_log_agent", "WARNING") as logs:
            text = self.model(cut(), StreamResponse(gemini_events("the report"))).generate("S", "U")
        self.assertEqual((text, self.waits), ("the report", [5]))
        self.assertEqual(self.session.calls[0]["json"], self.session.calls[1]["json"])
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertIsNone(logs.records[0].exc_info)
        self.assertIn("nothing is lost, sending the request again in 5 s (ConnectionResetError)", logs.output[0])
        self.assertNotIn("asleep", logs.output[0])

    def test_other_cuts(self):
        half_event = StreamResponse(['data: {"candidates": [{"cont'])
        self.assertEqual(self.model(half_event, StreamResponse(gemini_events("ok"))).generate("S", "U"), "ok")
        lines = claude_events("abc")[:6] + [reset()]
        self.assertEqual(self.model(StreamResponse(lines), StreamResponse(claude_events("abc")), config=CLAUDE)
                         .generate("S", "U"), "abc")

    def test_says_when_the_computer_slept(self):
        with patch("agent.llm.time.time", side_effect=[1000.0, 1000.0 + 1800]), \
                patch("agent.llm.time.monotonic", return_value=50.0):
            wall, awake = llm.time.time(), llm.time.monotonic()
            self.assertEqual(llm._asleep(wall, awake), " (this computer was asleep for about 30 min)")

    def test_gives_up_after_three(self):
        with self.assertRaisesRegex(llm.ModelConnectionLost, "cut 3 times, last error ConnectionResetError"):
            self.model(cut(), cut(), cut()).generate("S", "U")
        self.assertEqual(self.waits, [5, 20])

    def test_long_attempts_are_tried_twice_only(self):
        with patch.object(llm, "LONG_ATTEMPT_SECONDS", -1), self.assertRaisesRegex(llm.ModelConnectionLost, "2 times"):
            self.model(cut(), cut(), cut()).generate("S", "U")

    def test_http_and_model_errors_are_not_sent_again(self):
        for bad in (StreamResponse([], status=400, payload={"error": {"message": "bad"}}),
                    StreamResponse(['data: {"error": {"status": "INVALID_ARGUMENT"}}'])):
            with self.assertRaises(RuntimeError):
                self.model(bad).generate("S", "U")
        self.assertEqual(self.waits, [])


class LogTest(unittest.TestCase):
    def failed_cluster(self, error):
        with tempfile.TemporaryDirectory() as tmp, self.assertLogs("mongodb_log_agent", "WARNING") as logs, \
                patch.object(handler, "run_pipeline", side_effect=error), \
                patch.object(handler, "_has_day_data", return_value=True), self.assertRaises(RuntimeError):
            handler.run_all_clusters({"stage": "report", "log_date": "2026-12-29", "clusters": ["a"]},
                                     {"bucket": tmp, "storage_provider": "local", "prefix": "p", "group_id": "g"})
        return logs.records

    def test_only_a_cut_has_no_traceback(self):
        self.assertFalse(any(r.exc_info for r in self.failed_cluster(llm.ModelConnectionLost("cut"))))
        self.assertTrue(any(r.exc_info for r in self.failed_cluster(ValueError("bug"))))

    def test_node_report(self):
        for error, trace in ((llm.ModelConnectionLost("cut"), False), (ValueError("bug"), True)):
            with patch.object(report_stage, "write_fallback_report"), \
                    self.assertLogs("mongodb_log_agent", "WARNING") as logs:
                report_stage._node_failure(None, None, "d", "h", "mongodb", error, {}, [])
            self.assertEqual(bool(logs.records[0].exc_info), trace)


class ScriptTest(unittest.TestCase):
    def test_caffeinate_follows_the_script_and_is_optional(self):
        script = (ROOT / "samples/macos-local-atlas-folder-test.sh").read_text()
        block = script[script.index("if command -v caffeinate"):script.index('note "Collecting from Atlas into')]
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda: subprocess.run(  # noqa: E731
                ["/bin/bash", "-c", 'set -euo pipefail\nnote() { echo "$*"; }\n' + block + "wait\necho end $$"],
                env={"PATH": tmp, "OUT": f"{tmp}/args"}, capture_output=True, text=True, check=True).stdout
            self.assertTrue(run().startswith("end"))
            fake = Path(tmp, "caffeinate")
            fake.write_text('#!/bin/bash\necho "$*" > "$OUT"\n')
            fake.chmod(0o755)
            out = run()
            self.assertIn("stays awake", out)
            self.assertEqual(Path(tmp, "args").read_text().strip(), f"-i -w {out.split()[-1]}")


if __name__ == "__main__":
    unittest.main()
