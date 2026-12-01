#!/usr/bin/env python3
"""Stream a request to the deployed Vertex AI Agent Engine (ADK) diagnostic agent.

Prints model text, tool calls (stage started) and tool results (stage finished)
as soon as Agent Engine emits them.

    python3 scripts/stream_agent_engine.py --project P --region europe-west1 \
        --engine-id ENGINE_ID "Run the daily diagnostics for 2026-11-30"

--token-streaming also asks for partial (token-level) model text through
run_config streaming_mode=sse. Stage events stream without it.
Requires google-cloud-aiplatform[agent_engines] (see google_adk_agent/requirements.txt).
"""

from __future__ import annotations

import argparse
import json
import sys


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
    parser.add_argument("message")
    parser.add_argument("--project", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--engine-id", required=True)
    parser.add_argument("--user-id", default="ops")
    parser.add_argument("--session-id", help="reuse an existing session instead of creating one")
    parser.add_argument("--token-streaming", action="store_true",
                        help="request partial model text (run_config streaming_mode=sse)")
    parser.add_argument("--raw", action="store_true", help="print every event as JSON")
    args = parser.parse_args(argv)

    import vertexai
    from vertexai import agent_engines

    vertexai.init(project=args.project, location=args.region)
    remote = agent_engines.get(
        f"projects/{args.project}/locations/{args.region}/reasoningEngines/{args.engine_id}")
    session_id = args.session_id or remote.create_session(user_id=args.user_id)["id"]
    print(f"session {session_id}", file=sys.stderr, flush=True)

    kwargs = {"user_id": args.user_id, "session_id": session_id, "message": args.message}
    if args.token_streaming:
        kwargs["run_config"] = {"streaming_mode": "sse"}

    in_partial = False
    for event in remote.stream_query(**kwargs):
        if args.raw:
            print(json.dumps(event, default=str), flush=True)
            continue
        for kind, text in describe_event(event):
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
