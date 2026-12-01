"""Pub/Sub trigger: message parsing, ack/nack, run-once markers, command runner, worker loop."""
import json
import subprocess
import sys
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import pubsub_trigger as pt  # noqa: E402

TODAY = date(2026, 11, 6)
ENV = {"MONGODB_LOG_DIAG_PUBSUB_SUBSCRIPTION": "projects/p/subscriptions/mldiag-dates",
       "MONGODB_LOG_DIAG_PUBSUB_RUN_COMMAND": "python -m agent.run --date {date}",
       "MONGODB_LOG_DIAG_TIMEZONE": "Asia/Jerusalem", "MONGODB_LOG_DIAG_BUCKET": "results",
       "MONGODB_LOG_DIAG_RESULTS_PREFIX": "diag"}


def s(**kw):
    return pt.settings({**ENV, **kw})


class Msg:
    def __init__(self, data=b"", attributes=None, message_id="m1", delivery_attempt=1, publish_time=None):
        self.data, self.attributes = data if isinstance(data, bytes) else json.dumps(data).encode(), attributes or {}
        self.publish_time = publish_time
        self.message_id, self.delivery_attempt, self.acked, self.nacked = message_id, delivery_attempt, 0, 0

    def ack(self): self.acked += 1
    def nack(self): self.nacked += 1


class Runner:
    def __init__(self, fail=(), interrupt=()):
        self.calls, self.fail, self.interrupt = [], set(fail), set(interrupt)

    def run(self, log_date, stop):
        self.calls.append(log_date)
        if log_date in self.interrupt:
            raise pt.Interrupted("shutdown")
        if log_date in self.fail:
            raise pt.RunFailed("exit 1")


class Markers:
    """In-memory markers with GCS generation semantics."""
    def __init__(self, items=None):
        self.items = {k: (v, 1) for k, v in (items or {}).items()}
        self.writes = []

    def get(self, d):
        return self.items.get(d, (None, 0))

    def put(self, d, data, if_generation_match=None):
        current = self.items.get(d, (None, 0))[1]
        if if_generation_match is not None and if_generation_match != current:
            return False
        self.items[d] = (json.loads(json.dumps(data)), current + 1)
        self.writes.append((d, data["status"]))
        return True


class SettingsTest(unittest.TestCase):
    def test_short_subscription_uses_project(self):
        out = pt.settings({**ENV, "MONGODB_LOG_DIAG_PUBSUB_SUBSCRIPTION": "mldiag-dates",
                           "MONGODB_LOG_DIAG_PUBSUB_PROJECT": "proj"})
        self.assertEqual(out["subscription"], "projects/proj/subscriptions/mldiag-dates")
        self.assertEqual(out["markers"], "gcs")

    def test_invalid_settings(self):
        bad = [{"MONGODB_LOG_DIAG_PUBSUB_SUBSCRIPTION": ""},
               {"MONGODB_LOG_DIAG_PUBSUB_SUBSCRIPTION": "short"},
               {"MONGODB_LOG_DIAG_PUBSUB_RUN_CALLABLE": "agent.run:main"},  # both runners set
               {"MONGODB_LOG_DIAG_PUBSUB_RUN_COMMAND": ""},                  # no runner
               {"MONGODB_LOG_DIAG_TIMEZONE": "Mars/Base"},
               {"MONGODB_LOG_DIAG_PUBSUB_MAX_RUN_MINUTES": "0"},
               {"MONGODB_LOG_DIAG_BUCKET": "", "MONGODB_LOG_DIAG_PUBSUB_MARKERS": "gcs"}]
        for override in bad:
            with self.assertRaises(ValueError, msg=override):
                pt.settings({**ENV, **override})


class ParseTest(unittest.TestCase):
    def parse(self, data, attrs=None):
        return pt.parse_message(data if isinstance(data, bytes) else json.dumps(data).encode(), attrs, s(), TODAY)

    def test_formats(self):
        self.assertEqual(self.parse({"date": "2026-11-05"}), (["2026-11-05"], False))
        self.assertEqual(self.parse({"log_date": "2026-11-05", "force": True}), (["2026-11-05"], True))
        self.assertEqual(self.parse(b"2026-11-05\n"), (["2026-11-05"], False))
        self.assertEqual(self.parse("2026-11-05"), (["2026-11-05"], False))
        self.assertEqual(self.parse(b"", {"date": "2026-11-04", "force": "true"}), (["2026-11-04"], True))
        self.assertEqual(self.parse({"date": "2026-11-01"}, {"date": "2026-11-04"})[0], ["2026-11-04"])  # attribute wins
        self.assertEqual(self.parse({"dates": ["2026-11-05", "2026-11-04", "2026-11-05"]})[0],
                         ["2026-11-04", "2026-11-05"])
        self.assertEqual(self.parse(b"yesterday")[0], ["2026-11-05"])
        self.assertEqual(self.parse({"date": "TODAY"})[0], ["2026-11-06"])

    def test_rejections(self):
        for data in (b"[1, 2]", {"date": ""}, {"date": "2026-13-01"}, {"date": "05/11/2026"}, {"date": "2026-11-07"},
                     {"date": "2026-01-01"}, {"dates": []}, {"dates": "2026-11-05"},
                     {"dates": [(TODAY - timedelta(days=i)).isoformat() for i in range(40)]}):
            with self.assertRaises(pt.InvalidMessage, msg=data):
                self.parse(data)

    def test_relative_dates_use_configured_timezone(self):
        conf = s()
        jerusalem = datetime.now(timezone.utc).astimezone(pt.ZoneInfo("Asia/Jerusalem")).date()
        self.assertEqual(pt.today_in(conf), jerusalem)


def utc(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class PublishTimeTest(unittest.TestCase):
    """Default: the run date is the publish date (in MONGODB_LOG_DIAG_TIMEZONE) minus one day."""

    def parse(self, data=b"", attrs=None, published="2026-11-06T08:00:00Z", conf=None):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        return pt.parse_message(data, attrs, conf or s(), TODAY, utc(published) if published else None)

    def test_message_without_date_uses_publish_time_minus_one_day(self):
        for data in (b"", b"  ", b"{}", b"null", {"force": True}, {"source": "scheduler"}):
            self.assertEqual(self.parse(data)[0], ["2026-11-05"], data)
        self.assertEqual(self.parse(b"", {"force": "true"}), (["2026-11-05"], True))

    def test_publish_date_is_taken_in_configured_timezone(self):
        # 22:30 UTC on Nov 5 is 00:30 on Nov 6 in Jerusalem -> report for Nov 5
        self.assertEqual(self.parse(published="2026-11-05T22:30:00Z")[0], ["2026-11-05"])
        utc_conf = s(MONGODB_LOG_DIAG_TIMEZONE="UTC")
        self.assertEqual(self.parse(published="2026-11-05T22:30:00Z", conf=utc_conf)[0], ["2026-11-04"])

    def test_redelivery_after_midnight_keeps_the_same_date(self):
        # published Nov 6, retried on Nov 7 (TODAY moves on) -> still Nov 5
        out = pt.parse_message(b"", {}, s(), date(2026, 11, 7), utc("2026-11-06T08:00:00Z"))
        self.assertEqual(out[0], ["2026-11-05"])

    def test_explicit_date_wins_unless_source_is_publish_time(self):
        self.assertEqual(self.parse({"date": "2026-11-01"})[0], ["2026-11-01"])
        self.assertEqual(self.parse(b"2026-11-02")[0], ["2026-11-02"])
        self.assertEqual(self.parse(b"", {"date": "2026-11-03"})[0], ["2026-11-03"])
        self.assertEqual(self.parse(b"yesterday", published="2026-11-04T08:00:00Z")[0], ["2026-11-03"])
        forced = s(MONGODB_LOG_DIAG_PUBSUB_DATE_SOURCE="publish_time")
        self.assertEqual(self.parse({"date": "2026-11-01", "force": True}, conf=forced), (["2026-11-05"], True))
        self.assertEqual(self.parse(b"garbage", conf=forced)[0], ["2026-11-05"])

    def test_offset_and_validation(self):
        self.assertEqual(self.parse(conf=s(MONGODB_LOG_DIAG_PUBSUB_DATE_OFFSET_DAYS="0"))[0], ["2026-11-06"])
        self.assertEqual(self.parse(conf=s(MONGODB_LOG_DIAG_PUBSUB_DATE_OFFSET_DAYS="2"))[0], ["2026-11-04"])
        with self.assertRaises(pt.InvalidMessage):
            self.parse(published="2026-01-01T08:00:00Z")  # older than PUBSUB_MAX_AGE_DAYS
        for bad in ({"MONGODB_LOG_DIAG_PUBSUB_DATE_SOURCE": "body"}, {"MONGODB_LOG_DIAG_PUBSUB_DATE_OFFSET_DAYS": "-1"}):
            with self.assertRaises(ValueError):
                pt.settings({**ENV, **bad})

    def test_missing_publish_time_falls_back_to_today(self):
        self.assertEqual(self.parse(published=None)[0], ["2026-11-05"])

    def test_publish_time_types(self):
        class Timestamp:  # protobuf Timestamp returns a naive UTC datetime
            def ToDatetime(self): return datetime(2026, 11, 6, 8, 0)
        expected = datetime(2026, 11, 6, 8, 0, tzinfo=timezone.utc)
        for value in (expected, datetime(2026, 11, 6, 8, 0), Timestamp(), "2026-11-06T08:00:00Z",
                      datetime(2026, 11, 6, 10, 0, tzinfo=pt.ZoneInfo("Asia/Jerusalem"))):
            self.assertEqual(pt.publish_datetime(value), expected, value)
        self.assertIsNone(pt.publish_datetime("nope"))
        self.assertIsNone(pt.publish_datetime(None))

    def test_handle_records_publish_time_and_runs_previous_day(self):
        msg = Msg(b"", publish_time=utc("2026-11-06T08:00:00Z"))
        runner, markers = Runner(), Markers()
        self.assertEqual(pt.handle_message(msg, s(), runner, markers, threading.Event(), TODAY), "done")
        self.assertEqual((runner.calls, msg.acked), (["2026-11-05"], 1))
        self.assertEqual(markers.get("2026-11-05")[0]["publish_time"], "2026-11-06T08:00:00Z")


class HandleTest(unittest.TestCase):
    def handle(self, msg, runner=None, markers=None, conf=None, stop=None):
        runner, markers = runner or Runner(), markers if markers is not None else Markers()
        out = pt.handle_message(msg, conf or s(), runner, markers, stop or threading.Event(), TODAY)
        return out, runner, markers

    def test_success_acks_and_marks_done(self):
        msg = Msg({"date": "2026-11-05"}, message_id="abc", delivery_attempt=2)
        out, runner, markers = self.handle(msg)
        self.assertEqual((out, msg.acked, msg.nacked), ("done", 1, 0))
        self.assertEqual(runner.calls, ["2026-11-05"])
        record = markers.get("2026-11-05")[0]
        self.assertEqual((record["status"], record["message_id"], record["delivery_attempt"]), ("done", "abc", 2))
        self.assertEqual(markers.writes, [("2026-11-05", "running"), ("2026-11-05", "done")])

    def test_invalid_message_is_acked_without_running(self):
        msg = Msg(b"not a date")
        out, runner, _ = self.handle(msg)
        self.assertEqual((out, msg.acked, msg.nacked, runner.calls), ("invalid", 1, 0, []))

    def test_failure_nacks_and_records_error(self):
        msg = Msg({"date": "2026-11-05"})
        out, _, markers = self.handle(msg, runner=Runner(fail={"2026-11-05"}))
        self.assertEqual((out, msg.acked, msg.nacked), ("failed", 0, 1))
        self.assertEqual(markers.get("2026-11-05")[0]["error"], "exit 1")
        again = Msg({"date": "2026-11-05"})  # redelivery after a failure runs again
        out, runner, _ = self.handle(again, markers=markers)
        self.assertEqual((out, runner.calls, again.acked), ("done", ["2026-11-05"], 1))

    def test_duplicate_delivery_is_skipped(self):
        markers = Markers()
        self.handle(Msg({"date": "2026-11-05"}), markers=markers)
        dup = Msg({"date": "2026-11-05"})
        out, runner, _ = self.handle(dup, markers=markers)
        self.assertEqual((out, runner.calls, dup.acked), ("done", [], 1))
        forced = Msg({"date": "2026-11-05", "force": True})
        _, runner, _ = self.handle(forced, markers=markers)
        self.assertEqual(runner.calls, ["2026-11-05"])
        _, runner, _ = self.handle(Msg({"date": "2026-11-05"}), markers=markers,
                                   conf=s(MONGODB_LOG_DIAG_PUBSUB_SKIP_COMPLETED="false"))
        self.assertEqual(runner.calls, ["2026-11-05"])

    def test_running_elsewhere_nacks_until_stale(self):
        fresh = {"status": "running", "worker": "other", "started_at": pt._now()}
        msg = Msg({"date": "2026-11-05"})
        out, runner, _ = self.handle(msg, markers=Markers({"2026-11-05": fresh}))
        self.assertEqual((out, runner.calls, msg.nacked), ("busy", [], 1))
        old = (datetime.now(timezone.utc) - timedelta(minutes=180 + 16)).strftime("%Y-%m-%dT%H:%M:%SZ")
        msg = Msg({"date": "2026-11-05"})
        out, runner, _ = self.handle(msg, markers=Markers({"2026-11-05": {**fresh, "started_at": old}}))
        self.assertEqual((out, runner.calls, msg.acked), ("done", ["2026-11-05"], 1))

    def test_lost_claim_race_nacks(self):
        class Racing(Markers):
            def put(self, d, data, if_generation_match=None):
                if data["status"] == "running":
                    return False  # another worker created the marker first
                return super().put(d, data, if_generation_match)
        msg = Msg({"date": "2026-11-05"})
        out, runner, _ = self.handle(msg, markers=Racing())
        self.assertEqual((out, runner.calls, msg.nacked), ("busy", [], 1))

    def test_multiple_dates_stop_at_first_failure(self):
        msg = Msg({"dates": ["2026-11-03", "2026-11-04", "2026-11-05"]})
        out, runner, markers = self.handle(msg, runner=Runner(fail={"2026-11-04"}))
        self.assertEqual((out, runner.calls, msg.nacked), ("failed", ["2026-11-03", "2026-11-04"], 1))
        retry = Msg({"dates": ["2026-11-03", "2026-11-04", "2026-11-05"]})
        out, runner, _ = self.handle(retry, markers=markers)
        self.assertEqual((out, runner.calls, retry.acked), ("done", ["2026-11-04", "2026-11-05"], 1))

    def test_interrupted_run_nacks(self):
        msg = Msg({"date": "2026-11-05"})
        out, _, markers = self.handle(msg, runner=Runner(interrupt={"2026-11-05"}))
        self.assertEqual((out, msg.nacked), ("interrupted", 1))
        self.assertEqual(markers.get("2026-11-05")[0]["status"], "interrupted")

    def test_marker_store_outage_does_not_block_report(self):
        class Broken:
            def get(self, d): raise OSError("gcs down")
            def put(self, d, data, if_generation_match=None): raise OSError("gcs down")
        msg = Msg({"date": "2026-11-05"})
        out, runner, _ = self.handle(msg, markers=Broken())
        self.assertEqual((out, runner.calls, msg.acked), ("done", ["2026-11-05"], 1))


class CommandRunnerTest(unittest.TestCase):
    def test_date_substitution_env_and_exit_code(self):
        seen = {}

        class Proc:
            def __init__(self, code): self.code = code
            def wait(self, timeout=None): return self.code

        def popen(args, env):
            seen.update(args=args, date=env["MONGODB_LOG_DIAG_RUN_DATE"], trigger=env["MONGODB_LOG_DIAG_TRIGGER"])
            return Proc(seen.get("code", 0))

        r = pt.CommandRunner("python -m agent.run --date {date} --label 'day {date}'", 60, popen=popen)
        r.run("2026-11-05", threading.Event())
        self.assertEqual(seen["args"], ["python", "-m", "agent.run", "--date", "2026-11-05", "--label", "day 2026-11-05"])
        self.assertEqual((seen["date"], seen["trigger"]), ("2026-11-05", "pubsub"))
        seen["code"] = 3
        with self.assertRaisesRegex(pt.RunFailed, "code 3"):
            r.run("2026-11-05", threading.Event())

    def test_real_process_timeout_and_shutdown(self):
        py = sys.executable
        ok = pt.CommandRunner(f"{py} -c \"import os,sys; sys.exit(0 if os.environ['MONGODB_LOG_DIAG_RUN_DATE']=='{{date}}' else 4)\"",
                              30, poll_s=0.05)
        ok.run("2026-11-05", threading.Event())
        slow = pt.CommandRunner(f"{py} -c \"import time; time.sleep(30)\"", 0, poll_s=0.05)
        with self.assertRaisesRegex(pt.RunFailed, "timed out"):
            slow.run("2026-11-05", threading.Event())
        stop = threading.Event()
        stop.set()
        with self.assertRaises(pt.Interrupted):
            pt.CommandRunner(f"{py} -c \"import time; time.sleep(30)\"", 60, poll_s=0.05).run("2026-11-05", stop)
        with self.assertRaisesRegex(pt.RunFailed, "cannot start"):
            pt.CommandRunner("/nonexistent/binary {date}", 60).run("2026-11-05", threading.Event())

    def test_callable_runner(self):
        mod = type(sys)("fake_pipeline")
        mod.calls = []
        mod.run = lambda d: mod.calls.append(d) or (_ for _ in ()).throw(RuntimeError("boom")) if d == "bad" else mod.calls.append(d)
        sys.modules["fake_pipeline"] = mod
        r = pt.CallableRunner("fake_pipeline:run")
        r.run("2026-11-05", threading.Event())
        self.assertIn("2026-11-05", mod.calls)
        with self.assertRaisesRegex(pt.RunFailed, "boom"):
            r.run("bad", threading.Event())


class GcsMarkersTest(unittest.TestCase):
    def test_generation_precondition(self):
        class PreconditionFailed(Exception):
            pass

        class Blob:
            def __init__(self, store, name): self.store, self.name = store, name
            @property
            def generation(self): return self.store[self.name][1]
            def download_as_text(self): return self.store[self.name][0]
            def upload_from_string(self, text, content_type, if_generation_match=None):
                current = self.store.get(self.name, (None, 0))[1]
                if if_generation_match is not None and if_generation_match != current:
                    raise PreconditionFailed("412")
                self.store[self.name] = (text, current + 1)

        class Bucket:
            def __init__(self): self.store = {}
            def blob(self, name): return Blob(self.store, name)
            def get_blob(self, name): return Blob(self.store, name) if name in self.store else None

        class Client:
            def __init__(self): self.b = Bucket()
            def bucket(self, name): return self.b

        m = pt.GcsMarkers("results", "/diag/", client=Client())
        self.assertEqual(m.name("2026-11-05"), "diag/pubsub-runs/2026-11-05.json")
        self.assertEqual(m.get("2026-11-05"), (None, 0))
        self.assertTrue(m.put("2026-11-05", {"status": "running"}, if_generation_match=0))
        self.assertFalse(m.put("2026-11-05", {"status": "running"}, if_generation_match=0))  # second claim loses
        data, gen = m.get("2026-11-05")
        self.assertEqual((data["status"], gen), ("running", 1))
        self.assertTrue(m.put("2026-11-05", {"status": "done"}))
        self.assertEqual(m.get("2026-11-05")[0]["status"], "done")


class WorkerTest(unittest.TestCase):
    def test_worker_processes_messages_and_stops(self):
        msgs = [Msg({"date": "2026-11-05"}, message_id="1"), Msg(b"bad", message_id="2")]

        class Future:
            def __init__(self): self.cancelled = threading.Event()
            def cancel(self): self.cancelled.set()
            def result(self):
                self.cancelled.wait(5)
                raise RuntimeError("cancelled")

        class Subscriber:
            closed = False
            def subscribe(self, sub, callback, flow_control, await_callbacks_on_shutdown):
                self.sub, self.flow = sub, flow_control
                self.future = Future()
                for m in msgs:
                    callback(m)
                self.future.cancel()  # what the SIGTERM handler does
                return self.future
            def close(self): self.closed = True

        sub, runner = Subscriber(), Runner()
        conf = s()
        code = pt.run_worker(conf, runner, Markers(), subscriber=sub, flow_control={"max_messages": 1},
                             install_signals=False)
        self.assertEqual(sub.sub, "projects/p/subscriptions/mldiag-dates")
        self.assertTrue(sub.closed)
        self.assertEqual(runner.calls, ["2026-11-05"])
        self.assertEqual([(m.acked, m.nacked) for m in msgs], [(1, 0), (1, 0)])
        self.assertEqual(code, 1)  # future ended without a shutdown signal -> non-zero so the platform restarts it

    def test_cli_single_date(self):
        import os
        from unittest import mock
        env = {"MONGODB_LOG_DIAG_PUBSUB_RUN_COMMAND": f"{sys.executable} -c \"import sys; sys.exit(0)\"",
               "MONGODB_LOG_DIAG_PUBSUB_MARKERS": "off", "MONGODB_LOG_DIAG_TIMEZONE": "UTC"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(pt.main(["--date", "yesterday"]), 0)
            self.assertEqual(pt.main(["--date", "2999-01-01"]), 2)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(pt.main(["--date", "yesterday"]), 2)  # no run command configured


if __name__ == "__main__":
    unittest.main()
