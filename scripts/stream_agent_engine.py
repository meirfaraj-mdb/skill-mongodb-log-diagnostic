#!/usr/bin/env python3
"""Stream a request to the deployed Vertex AI Agent Engine (ADK) diagnostic agent.

Prints model text, tool calls (stage started) and tool results (stage finished)
as soon as Agent Engine emits them.

    python3 scripts/stream_agent_engine.py --project P --region europe-west1 \
        --engine-id ENGINE_ID "Run the daily diagnostics for 2026-11-30"

--token-streaming also asks for partial (token-level) model text through
run_config streaming_mode=sse. Stage events stream without it.

--one-request-per-stage DATE sends each stage as its own request in the same session
(extract, report, cluster-summary in existing-bucket mode; --stages to change the list). Agent Engine
limits the duration of ONE request, and a full run in one request adds the stages up: the last stage
(cluster-summary) is the one cut ("ADK stage request ended ... stage=cluster-summary"). One request per
stage gives every stage the whole limit. A request that still ends early can be re-sent: the agent joins
the stage still running for that date instead of restarting it.

    python3 scripts/stream_agent_engine.py --project P --region R --engine-id E \
        --one-request-per-stage 2026-11-30
Requires google-cloud-aiplatform[agent_engines] (see google_adk_agent/requirements.txt).
"""

from __future__ import annotations

import argparse
import json
import sys
import time

DEFAULT_STAGES = "extract,report,cluster-summary"


def describe_event(event) -> list[tuple[str, str]]:
    """Return (kind, text) lines for one Agent Engine event (dict or JSON string)."""
    if isinstance(event, str):
        try:
            event = json.loads(event)
        except ValueError:
            return [("raw", event)]
    if not isinstance(event, dict):
        return [("raw", str(event))]
    lines = []
    if event.get("error_code") or event.get("error_message"):
        lines.append(("error", f"{event.get('error_code', '')} {event.get('error_message', '')}".strip()))
    partial = bool(event.get("partial"))
    for part in (event.get("content") or {}).get("parts") or []:
        if part.get("text"):
            lines.append(("partial" if partial else "text", part["text"]))
        call = part.get("function_call")
        if call:
            args = call.get("args") or {}
            lines.append(("call", f"{call.get('name')} {json.dumps(args, sort_keys=True)}"))
        response = part.get("function_response")
        if response:
            body = response.get("response") or {}
            status = body.get("status", "returned")
            detail = f" ({body['elapsed_seconds']}s)" if "elapsed_seconds" in body else ""
            error = f" - {body['error']}" if body.get("error") else ""
            lines.append(("result", f"{response.get('name')} {body.get('stage', '')} {status}{detail}{error}"
                                    .replace("  ", " ")))
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("message", nargs="?", help="free-text request (omit with --one-request-per-stage)")
    parser.add_argument("--one-request-per-stage", metavar="DATE",
                        help="run the pipeline for DATE with one request per stage (see the module doc)")
    parser.add_argument("--stages", default=DEFAULT_STAGES,
                        help=f"stages for --one-request-per-stage, comma separated (default {DEFAULT_STAGES}; "
                             "Atlas API mode: download,extract,observability,report,cluster-summary)")
    parser.add_argument("--project", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--engine-id", required=True)
    parser.add_argument("--user-id", default="ops")
    parser.add_argument("--session-id", help="reuse an existing session instead of creating one")
    parser.add_argument("--token-streaming", action="store_true",
                        help="request partial model text (run_config streaming_mode=sse)")
    parser.add_argument("--raw", action="store_true", help="print every event as JSON")
    args = parser.parse_args(argv)
    if bool(args.message) == bool(args.one_request_per_stage):
        parser.error("give either a message or --one-request-per-stage DATE")

    import vertexai
    from vertexai import agent_engines

    vertexai.init(project=args.project, location=args.region)
    remote = agent_engines.get(
        f"projects/{args.project}/locations/{args.region}/reasoningEngines/{args.engine_id}")
    session_id = args.session_id or remote.create_session(user_id=args.user_id)["id"]
    print(f"session {session_id}", file=sys.stderr, flush=True)

    if args.one_request_per_stage:
        stages = [s.strip() for s in args.stages.split(",") if s.strip()]
        for stage in stages:
            message = (f"Run only stage {stage} for {args.one_request_per_stage} "
                       "(one run_diagnostic_stage call), then report its status.")
            started = time.monotonic()
            print(f"== request: stage {stage}", file=sys.stderr, flush=True)
            results = _stream(remote, args, session_id, message)
            print(f"== stage {stage}: request {time.monotonic() - started:.0f}s", file=sys.stderr, flush=True)
            if any(" failed" in r for r in results) and stage != "extract":
                print(f"Stopping: stage {stage} failed. Re-run it alone with --stages {stage}.", file=sys.stderr)
                return 1
            if not results:
                print(f"Stopping: no result for stage {stage} (request ended early?). Re-send it with --stages "
                      f"{stage}: a stage still running is joined, not restarted.", file=sys.stderr)
                return 1
        return 0
    _stream(remote, args, session_id, args.message)
    return 0


def _stream(remote, args, session_id: str, message: str) -> list[str]:
    """Stream one request; print its events; return the tool-result lines."""
    kwargs = {"user_id": args.user_id, "session_id": session_id, "message": message}
    if args.token_streaming:
        kwargs["run_config"] = {"streaming_mode": "sse"}
    results: list[str] = []
    in_partial = False
    for event in remote.stream_query(**kwargs):
        if args.raw:
            print(json.dumps(event, default=str), flush=True)
            results.extend(text for kind, text in describe_event(event) if kind == "result")
            continue
        for kind, text in describe_event(event):
            if kind == "result":
                results.append(text)
            if kind == "partial":
                print(text, end="", flush=True)
                in_partial = True
                continue
            if in_partial:
                # The final non-partial event repeats the streamed text; skip it.
                print(flush=True)
                in_partial = False
                if kind == "text":
                    continue
            prefix = {"call": "▶ ", "result": "✔ ", "error": "✖ ", "raw": ""}.get(kind, "")
            print(f"{prefix}{text}", flush=True)
    return results


if __name__ == "__main__":
    sys.exit(main())
