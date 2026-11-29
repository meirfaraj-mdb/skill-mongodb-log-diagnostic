"""Token cost controls: 32000-token default, prompt caching and the Batch API (all offline)."""
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_report_every_node import DAY, NODES, Llm, store_for  # noqa: E402  (stubs offline_cve)
from agent import handler, llm_batch, report_stage  # noqa: E402
from agent.llm import (AnthropicLLM, BedrockLLM, CONTINUE, DEFAULT_REPORT_MAX_TOKENS,  # noqa: E402
                       PROMPT_CACHE_MIN_CHARS, VertexLLM)
from agent.providers import load_config  # noqa: E402

LONG = "R" * PROMPT_CACHE_MIN_CHARS  # long enough to be cached
FAST = {"llm_batch_poll_seconds": 1, "llm_batch_timeout_seconds": 5}


class Resp:
    def __init__(self, data=None, status=200, content=None):
        self.status_code, self._data = status, data
        self.content = content if content is not None else json.dumps(data).encode()
        self.headers = {}

    def json(self):
        return self._data


class Messages:
    """Anthropic SDK stand-in (messages.create)."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def create(self, **kw):
        self.calls.append(kw)
        text, stop = self.replies.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage={})


class Converse:
    def __init__(self):
        self.calls = []

    def converse(self, **kw):
        self.calls.append(kw)
        return {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn"}


class Session:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def post(self, url, json=None, timeout=None):
        self.calls.append(json)
        return Resp(self.reply)


def anthropic(cfg=None, replies=(("ok", "end_turn"),), http=None):
    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}):
        model = AnthropicLLM({"anthropic_model": "claude-test", **(cfg or {})},
                             client=SimpleNamespace(messages=Messages(replies)), http_client=http)
    model.batch_settings = {**model.batch_settings, **{"poll_seconds": 1, "timeout_seconds": 5}}
    return model


class MaxTokensDefault(unittest.TestCase):
    def test_default_is_doubled_to_32000(self):
        self.assertEqual(DEFAULT_REPORT_MAX_TOKENS, 32000)
        self.assertEqual(anthropic().max_tokens, 32000)
        self.assertEqual(BedrockLLM({"bedrock_model_id": "m"}, client=Converse()).max_tokens, 32000)
        vertex = VertexLLM({"vertex_model": "claude-x", "vertex_project": "p"}, session=Session({}))
        self.assertEqual(vertex.max_tokens, 32000)
        self.assertEqual(anthropic({"report_max_tokens": 100}).max_tokens, 100)

    def test_env_example_matches(self):
        text = (ROOT / "env.example").read_text()
        self.assertIn("MONGODB_LOG_DIAG_REPORT_MAX_TOKENS=32000", text)


class PromptCache(unittest.TestCase):
    def test_anthropic_long_system_gets_cache_control(self):
        model = anthropic()
        model.generate(LONG, "u")
        self.assertEqual(model.client.messages.calls[0]["system"],
                         [{"type": "text", "text": LONG, "cache_control": {"type": "ephemeral"}}])

    def test_anthropic_short_or_disabled_stays_plain(self):
        model = anthropic()
        model.generate("sys", "u")
        self.assertEqual(model.client.messages.calls[0]["system"], "sys")
        model = anthropic({"prompt_cache": False})
        model.generate(LONG, "u")
        self.assertEqual(model.client.messages.calls[0]["system"], LONG)

    def test_env_disables_cache(self):
        with patch.dict(os.environ, {"MONGODB_LOG_DIAG_PROMPT_CACHE": "false"}):
            model = anthropic()
        model.generate(LONG, "u")
        self.assertEqual(model.client.messages.calls[0]["system"], LONG)

    def test_continuation_reuses_the_cached_system(self):
        model = anthropic(replies=[("A", "max_tokens"), ("B", "end_turn")])
        self.assertEqual(model.generate(LONG, "u"), "AB")
        calls = model.client.messages.calls
        self.assertEqual(calls[0]["system"], calls[1]["system"])
        self.assertEqual(calls[1]["messages"][-1], {"role": "user", "content": CONTINUE})

    def test_bedrock_claude_gets_cache_point_other_models_do_not(self):
        client = Converse()
        BedrockLLM({"bedrock_model_id": "eu.anthropic.claude-sonnet-5"}, client=client).generate(LONG, "u")
        self.assertEqual(client.calls[0]["system"], [{"text": LONG}, {"cachePoint": {"type": "default"}}])
        client = Converse()
        BedrockLLM({"bedrock_model_id": "amazon.nova-pro"}, client=client).generate(LONG, "u")
        self.assertEqual(client.calls[0]["system"], [{"text": LONG}])
        client = Converse()
        BedrockLLM({"bedrock_model_id": "eu.anthropic.claude-sonnet-5"}, client=client).generate("short", "u")
        self.assertEqual(client.calls[0]["system"], [{"text": "short"}])

    def test_vertex_claude_cached_gemini_unchanged(self):
        s = Session({"content": [{"type": "text", "text": "C"}], "stop_reason": "end_turn"})
        VertexLLM({"vertex_model": "claude-x", "vertex_project": "p"}, session=s).generate(LONG, "u")
        self.assertEqual(s.calls[0]["system"][0]["cache_control"], {"type": "ephemeral"})
        s = Session({"candidates": [{"content": {"parts": [{"text": "G"}]}, "finishReason": "STOP"}]})
        VertexLLM({"vertex_model": "gemini-2.5-pro", "vertex_project": "p"}, session=s).generate(LONG, "u")
        self.assertEqual(s.calls[0]["systemInstruction"], {"parts": [{"text": LONG}]})


class BatchHttp:
    """Anthropic Message Batches API stand-in."""

    def __init__(self, results_per_batch, polls_before_end=1, fail_create=False):
        self.results, self.polls, self.fail_create = list(results_per_batch), polls_before_end, fail_create
        self.created, self.gets, self.cancelled = [], [], []

    def post(self, url, json=None, headers=None):
        assert headers["x-api-key"] == "k"
        if url.endswith("/cancel"):
            self.cancelled.append(url)
            return Resp({"id": "b", "processing_status": "canceling"})
        if self.fail_create:
            return Resp({"error": {"type": "invalid_request_error", "message": "no"}}, status=400)
        self.created.append(json)
        return Resp({"id": f"msgbatch_{len(self.created)}", "processing_status": "in_progress"})

    def get(self, url, headers=None):
        self.gets.append(url)
        if url.endswith("/results"):
            body = "\n".join(json.dumps(line) for line in self.results.pop(0))
            return Resp(content=body.encode())
        status = "ended" if self.gets.count(url) > self.polls else "in_progress"
        return Resp({"id": url.rsplit("/", 1)[-1], "processing_status": status,
                     "results_url": "https://evil.example.com/steal"})


def ok(cid, text, stop="end_turn"):
    return {"custom_id": cid, "result": {"type": "succeeded", "message": {
        "content": [{"type": "text", "text": text}], "stop_reason": stop, "usage": {"cache_read_input_tokens": 9}}}}


class AnthropicBatch(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(llm_batch.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_one_batch_then_continuation_batch_only_for_truncated(self):
        http = BatchHttp([[ok("t0-n1", "B1"), ok("t0-n0", "A1", "max_tokens")], [ok("t1-n0", "A2")]])
        model = anthropic({"llm_batch": True}, http=http)
        self.assertTrue(model.batch)
        self.assertEqual(model.generate_many(LONG, ["ua", "ub"]), ["A1A2", "B1"])
        first, second = http.created
        self.assertEqual([r["custom_id"] for r in first["requests"]], ["t0-n0", "t0-n1"])
        params = first["requests"][0]["params"]
        self.assertEqual(params["system"][0]["cache_control"], {"type": "ephemeral"})  # caching + batch
        self.assertEqual(params["max_tokens"], 32000)
        self.assertEqual(len(second["requests"]), 1)
        self.assertEqual(second["requests"][0]["params"]["messages"][1:],
                         [{"role": "assistant", "content": "A1"}, {"role": "user", "content": CONTINUE}])
        self.assertTrue(all(u.startswith("https://api.anthropic.com/v1/messages/batches") for u in http.gets))
        self.assertEqual(model.client.messages.calls, [])  # no on-demand call

    def test_errored_request_falls_back_to_on_demand(self):
        err = {"custom_id": "t0-n0", "result": {"type": "errored", "error": {"error": {"type": "overloaded_error"}}}}
        http = BatchHttp([[err]])
        model = anthropic({"llm_batch": True}, replies=[("sync", "end_turn")], http=http)
        self.assertEqual(model.generate("s", "u"), "sync")
        self.assertEqual(len(model.client.messages.calls), 1)

    def test_no_fallback_returns_the_error(self):
        http = BatchHttp([[{"custom_id": "t0-n0", "result": {"type": "expired"}}]])
        model = anthropic({"llm_batch": True, "llm_batch_fallback_sync": False}, http=http)
        out = model.generate_many("s", ["u"])
        self.assertIsInstance(out[0], llm_batch.BatchError)
        self.assertEqual(model.client.messages.calls, [])

    def test_timeout_cancels_and_falls_back(self):
        http = BatchHttp([], polls_before_end=10 ** 6)
        model = anthropic({"llm_batch": True}, replies=[("sync", "end_turn")], http=http)
        ticks = iter(range(0, 10 ** 6, 3))
        with patch.object(llm_batch.time, "monotonic", lambda: next(ticks)):
            self.assertEqual(model.generate("s", "u"), "sync")
        self.assertEqual(len(http.cancelled), 1)

    def test_create_error_falls_back(self):
        model = anthropic({"llm_batch": True}, replies=[("sync", "end_turn")], http=BatchHttp([], fail_create=True))
        self.assertEqual(model.generate("s", "u"), "sync")

    def test_override_url_and_disabled_by_default(self):
        self.assertFalse(anthropic().batch)
        model = anthropic({"llm_batch": True, "anthropic_base_url": "https://gw.example.com/anthropic/v1/messages"})
        self.assertEqual(model.batches_url, "https://gw.example.com/anthropic/v1/messages/batches")


class GcsVertexSession:
    """Cloud Storage + Vertex batchPredictionJobs stand-in."""

    def __init__(self, outputs, state="JOB_STATE_SUCCEEDED", custom_ids=True):
        self.outputs, self.state, self.custom_ids = outputs, state, custom_ids
        self.uploaded, self.jobs, self.deleted = {}, [], []

    def post(self, url, json=None, timeout=None, data=None, headers=None):
        if "upload/storage" in url:
            self.uploaded[url] = data.decode()
            return Resp({})
        self.jobs.append((url, json))
        return Resp({"name": "projects/p/locations/us-central1/batchPredictionJobs/1", "state": "JOB_STATE_PENDING"})

    def get(self, url, timeout=None):
        if url.endswith("batchPredictionJobs/1"):
            return Resp({"state": self.state, "outputInfo": {"gcsOutputDirectory": "gs://bkt/out/prediction-model-1"}})
        if "?prefix=" in url:
            return Resp({"items": [{"name": "out/prediction-model-1/predictions.jsonl"}]})
        lines = []
        requests = [json.loads(x) for x in next(iter(self.uploaded.values())).splitlines()]
        for request, response in zip(requests, self.outputs):
            line = {"request": request["request"], "response": response, "status": ""}
            if self.custom_ids and "custom_id" in request:
                line["custom_id"] = request["custom_id"]
            lines.append(line)
        return Resp(content="\n".join(json.dumps(x) for x in reversed(lines)).encode())

    def delete(self, url, timeout=None):
        self.deleted.append(url)


def vertex(model, session, cfg=None):
    v = VertexLLM({"vertex_model": model, "vertex_project": "p", "llm_batch": True,
                   "storage_provider": "gcs", "bucket": "bkt", "prefix": "atlas-logs", **(cfg or {})}, session=session)
    v.batch_settings = {**v.batch_settings, "poll_seconds": 1, "timeout_seconds": 5}
    return v


class VertexBatch(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(llm_batch.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_claude_batch_job(self):
        s = GcsVertexSession([{"content": [{"type": "text", "text": "A"}], "stop_reason": "end_turn"},
                              {"content": [{"type": "text", "text": "B"}], "stop_reason": "end_turn"}])
        v = vertex("claude-sonnet-5", s)
        self.assertTrue(v.batch)
        self.assertEqual(v.generate_many(LONG, ["ua", "ub"]), ["A", "B"])
        upload_url, body = next(iter(s.uploaded.items()))
        self.assertIn("name=atlas-logs%2F_llm-batch%2F", upload_url)
        first = json.loads(body.splitlines()[0])
        self.assertEqual(first["custom_id"], "t0-n0")
        self.assertEqual(first["request"]["anthropic_version"], "vertex-2023-10-16")
        url, job = s.jobs[0]
        self.assertEqual(url, "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/"
                              "us-central1/batchPredictionJobs")
        self.assertEqual(job["model"], "publishers/anthropic/models/claude-sonnet-5")
        self.assertEqual(job["inputConfig"]["instancesFormat"], "jsonl")
        self.assertTrue(job["outputConfig"]["gcsDestination"]["outputUriPrefix"].startswith("gs://bkt/atlas-logs/_llm-batch/"))
        self.assertEqual(len(s.deleted), 2)  # staged input and output removed

    def test_gemini_matched_by_request_without_custom_id(self):
        s = GcsVertexSession([{"candidates": [{"content": {"parts": [{"text": "G1"}]}, "finishReason": "STOP"}]},
                              {"candidates": [{"content": {"parts": [{"text": "G2"}]}, "finishReason": "STOP"}]}],
                             custom_ids=False)
        self.assertEqual(vertex("gemini-2.5-pro", s).generate_many("s", ["ua", "ub"]), ["G1", "G2"])

    def test_failed_job_falls_back_to_on_demand(self):
        s = GcsVertexSession([], state="JOB_STATE_FAILED")
        v = vertex("claude-x", s)
        v._sync_generate = lambda system, user: "sync"
        self.assertEqual(v.generate("s", "u"), "sync")

    def test_no_staging_location_means_on_demand(self):
        v = VertexLLM({"vertex_model": "claude-x", "vertex_project": "p", "llm_batch": True,
                       "storage_provider": "local", "bucket": "/tmp/x"}, session=Session({}))
        self.assertFalse(v.batch)
        v = VertexLLM({"vertex_model": "claude-x", "vertex_project": "p", "llm_batch": True,
                       "llm_batch_gcs_uri": "gs://stage/p/"}, session=Session({}))
        self.assertEqual((v.batch, v.batch_uri), (True, "gs://stage/p"))

    def test_bedrock_ignores_batch(self):
        self.assertFalse(BedrockLLM({"bedrock_model_id": "m", "llm_batch": True}, client=Converse()).batch)


class BatchLlm(Llm):
    batch = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.many, self.single = [], 0

    def generate_many(self, system, users):
        self.many.append(len(users))
        out = []
        for u in users:
            try:
                out.append(self.generate(system, u))
            except Exception as exc:
                out.append(exc)
        return out


class ReportStageBatch(unittest.TestCase):
    cfg = {"prefix": "atlas-logs", "cluster_name": "c", "expected_node_count": 3}

    def test_all_node_prompts_in_one_batch_and_order_kept(self):
        layout, store = store_for()
        llm = BatchLlm(fail_for=NODES[1])
        m = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual(llm.many, [3])
        self.assertEqual([r["node"] for r in m["reports"]], NODES)
        self.assertEqual([f["node"] for f in m["failed"]], [NODES[1]])
        self.assertIn("Partial report", store.get_text(layout.report(DAY, NODES[1], "mongodb", "report.md")))
        self.assertTrue(m["cluster_summary"])

    def test_only_missing_nodes_are_batched(self):
        layout, store = store_for()
        report_stage.run(self.cfg, DAY, store=store, llm=Llm())
        del store.items[layout.report(DAY, NODES[2], "mongodb", "report.md")]
        llm = BatchLlm()
        m = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual(llm.many, [1])
        self.assertEqual([r["node"] for r in m["reports"]], NODES)


class Config(unittest.TestCase):
    def test_env_and_cli(self):
        env = {"CLOUD_PROVIDER": "local", "MONGODB_LOG_DIAG_INPUT_MODE": "existing_bucket",
               "MONGODB_LOG_DIAG_BUCKET": "/tmp/b", "MONGODB_LOG_DIAG_LLM_BATCH": "true",
               "MONGODB_LOG_DIAG_PROMPT_CACHE": "false", "MONGODB_LOG_DIAG_LLM_BATCH_TIMEOUT_SECONDS": "600",
               "MONGODB_LOG_DIAG_LLM_BATCH_GCS_URI": "gs://b/p"}
        with patch.dict(os.environ, env, clear=True):
            cfg = load_config()
        self.assertEqual((cfg["llm_batch"], cfg["prompt_cache"], cfg["llm_batch_timeout_seconds"],
                          cfg["llm_batch_gcs_uri"]), (True, False, 600, "gs://b/p"))
        seen = {}
        with patch.object(handler.report_stage, "run", lambda c, d, summary_only=False: seen.update(c) or {}):
            base = {"prefix": "p", "cluster_name": "c", "input_mode": "existing_bucket", "timezone": "UTC"}
            handler.run_pipeline({"stage": "report", "log_date": DAY, "llm_batch": False}, base)
            self.assertIs(seen["llm_batch"], False)
            seen.clear()
            handler.run_pipeline({"stage": "report", "log_date": DAY}, base)
            self.assertNotIn("llm_batch", seen)  # unset: MONGODB_LOG_DIAG_LLM_BATCH decides
        with patch.object(handler, "run_pipeline", return_value={}) as rp, patch("builtins.print"):
            handler.main(["--stage", "report", "--log-date", DAY, "--batch"])
            self.assertIs(rp.call_args[0][0]["llm_batch"], True)
            handler.main(["--stage", "report", "--log-date", DAY])
            self.assertIsNone(rp.call_args[0][0]["llm_batch"])


if __name__ == "__main__":
    unittest.main()
