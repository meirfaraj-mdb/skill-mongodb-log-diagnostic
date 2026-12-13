"""ADK model that runs the orchestration agent on the in-process local model (agent/embedded_llm.py).

No server, no LiteLLM: the same loaded GGUF model as the local reports. Tool calls do not depend on a
model's native tool-call template: every turn is answered as one JSON object constrained by a grammar
(llama.cpp response_format with a schema), either {"action": "call", "tool": ..., "args": {...}} or
{"action": "reply", "text": ...}, and converted to ADK function calls / text.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, AsyncGenerator

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from .common import logger

_PROTOCOL = (
    "\n\nTOOL PROTOCOL. Answer every turn with exactly one JSON object and nothing else:\n"
    '- to call a tool: {"action": "call", "tool": "<tool name>", "args": {<arguments>}}\n'
    '- to write to the user: {"action": "reply", "text": "<message>"}\n'
    "Call one tool per turn. After a tool result arrives, either call the next tool or reply.\n"
    "Available tools (JSON schema of their arguments):\n"
)


def _declaration(tool) -> dict:
    try:
        declaration = tool._get_declaration()  # noqa: SLF001 - ADK's public tools all implement it
    except Exception:  # noqa: BLE001
        declaration = None
    data = declaration.model_dump(exclude_none=True, mode="json") if declaration is not None else {}
    return {"name": tool.name, "description": data.get("description") or getattr(tool, "description", ""),
            "parameters": data.get("parameters") or data.get("parameters_json_schema") or {}}


def _schema(tool_names: list[str]) -> dict:
    return {"type": "object",
            "properties": {"action": {"type": "string", "enum": ["call", "reply"] if tool_names else ["reply"]},
                           "tool": {"type": "string", "enum": tool_names or [""]},
                           "args": {"type": "object"},
                           "text": {"type": "string"}},
            "required": ["action"]}


def _messages(llm_request: LlmRequest) -> list[dict]:
    system = llm_request.config.system_instruction if llm_request.config else None
    if isinstance(system, types.Content):
        system = "\n".join(p.text for p in system.parts or [] if p.text)
    tools = [_declaration(t) for t in (llm_request.tools_dict or {}).values()]
    system = (system or "") + (_PROTOCOL + json.dumps(tools, indent=1) if tools else "")
    messages = [{"role": "system", "content": system}] if system else []
    for content in llm_request.contents or []:
        role = "assistant" if content.role == "model" else "user"
        for part in content.parts or []:
            if part.text and not part.thought:
                text = part.text if role == "user" else json.dumps({"action": "reply", "text": part.text})
            elif part.function_call:
                text = json.dumps({"action": "call", "tool": part.function_call.name,
                                   "args": part.function_call.args or {}})
            elif part.function_response:
                text = (f"Tool result for {part.function_response.name}: "
                        + json.dumps(part.function_response.response, default=str)[:20000])
                role = "user"
            else:
                continue
            if messages and messages[-1]["role"] == role and role != "system":
                messages[-1]["content"] += "\n\n" + text
            else:
                messages.append({"role": role, "content": text})
    if not messages or messages[-1]["role"] != "user":
        messages.append({"role": "user", "content": "Continue as instructed."})
    return messages


def parse_turn(raw: str, tool_names: list[str]) -> types.Content:
    """Model JSON -> ADK content (function call or text). Invalid output becomes plain text."""
    try:
        data: Any = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("action") == "call" and data.get("tool") in tool_names:
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        call = types.FunctionCall(id=f"local-{uuid.uuid4().hex[:12]}", name=data["tool"], args=args)
        return types.Content(role="model", parts=[types.Part(function_call=call)])
    text = data.get("text") if isinstance(data, dict) and isinstance(data.get("text"), str) else raw
    return types.Content(role="model", parts=[types.Part(text=text.strip() or "(no answer)")])


class EmbeddedAdkLlm(BaseLlm):
    """ADK BaseLlm backed by the shared in-process llama.cpp engine."""

    model: str = "embedded"
    max_tokens: int = 2048

    async def generate_content_async(self, llm_request: LlmRequest,
                                     stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        from . import embedded_llm
        tool_names = list((llm_request.tools_dict or {}).keys())
        messages = _messages(llm_request)
        try:
            engine = await asyncio.to_thread(embedded_llm.get_engine, None)
            raw, finish, usage = await asyncio.to_thread(
                engine.chat, messages, self.max_tokens, 0.1,
                {"type": "json_object", "schema": _schema(tool_names)})
        except Exception as exc:  # report as an ADK error event instead of crashing the runner
            logger.exception("Embedded ADK model failed")
            yield LlmResponse(error_code="LOCAL_MODEL_ERROR", error_message=f"{type(exc).__name__}: {exc}"[:500])
            return
        logger.info("Embedded ADK turn finish=%s usage=%s", finish, usage)
        yield LlmResponse(content=parse_turn(raw, tool_names), partial=False, turn_complete=True)
