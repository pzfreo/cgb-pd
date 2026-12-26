"""Turn ``agy --output-format stream-json`` into a concise, committable fixture log.

Drops raw paths/session IDs and image payloads so ``logs/<run>/<id>.log`` is safe
to publish alongside a CADGenBench submission.
"""

import json
import os
import sys
import time


work = sys.argv[1] if len(sys.argv) > 1 else "."
log_path = os.path.join(work, "filtered.log")
t0 = time.time()
partup_count = 0
mcp_calls = 0


def stamp() -> str:
    return f"[{int(time.time() - t0):4d}s]"


def emit(line: str, key: bool = False) -> None:
    with open(log_path, "a") as handle:
        handle.write(line + "\n")
    if key:
        print(line, flush=True)


def compact(value, limit: int = 180) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, separators=(",", ":"))
    return str(value or "").replace("\n", " ").strip()[:limit]


for raw in sys.stdin:
    try:
        event = json.loads(raw)
    except Exception:
        continue

    kind = event.get("event", "")
    if kind == "init":
        init = event.get("init", {})
        emit(
            f"{stamp()} session model={init.get('model', '')} "
            f"mode={init.get('permission_mode', '')}",
            key=False,
        )
        continue

    if kind == "result":
        result = event.get("result", {})
        usage = result.get("usage", {})
        emit(
            f"{stamp()} RESULT {result.get('status', '')} "
            f"turns={result.get('num_turns', 0)} "
            f"in={usage.get('input_tokens', 0)} "
            f"out={usage.get('output_tokens', 0)} "
            f"thinking={usage.get('thinking_tokens', 0)} "
            f"partup_cmds={partup_count} mcp_calls={mcp_calls}",
            key=True,
        )
        continue

    if kind not in ("step_update", "error"):
        continue
    if kind == "error":
        emit(f"{stamp()} ERROR: {compact(event)}", key=True)
        continue

    step = event.get("step_update", {})
    step_type = step.get("step_type", "")
    state = step.get("state", "")
    tool = step.get("tool_info") or {}

    if tool:
        if state == "ACTIVE":
            continue
        name = (
            tool.get("name")
            or step.get("tool_name")
            or tool.get("tool_name")
            or tool.get("canonical_name")
            or "tool"
        )
        params = tool.get("parameters") or tool.get("input") or {}
        output = tool.get("output") or tool.get("result") or ""

        if name == "call_mcp_tool":
            mcp_calls += 1
            inner = params.get("ToolName") if isinstance(params, dict) else ""
            emit(f"{stamp()} WARNING unexpected MCP call: {inner}", key=True)
            continue

        if name == "run_command" and isinstance(params, dict):
            cmd = str(params.get("CommandLine") or "")
            if "partup" in cmd:
                partup_count += 1
                emit(f"{stamp()} partup #{partup_count}: {compact(cmd, 140)}", key=True)
            else:
                emit(f"{stamp()} . run_command: {compact(cmd, 110)}", key=False)
        else:
            emit(f"{stamp()} . {name}: {compact(params, 100)}", key=False)

        low = compact(output, 240).lower()
        if low and any(
            token in low
            for token in (
                '"ok":true',
                '"ok":false',
                "e_syntax",
                "e_model",
                "e_export",
                "e_render",
                "error",
                "warning",
                "output.step",
            )
        ):
            emit(f"{stamp()}   <- {compact(output, 200)}", key=True)
    elif step_type == "agent_response" and state == "DONE":
        text = compact(step.get("text_delta"), 240)
        if text:
            emit(f"{stamp()} chat: {text}", key=True)
    elif "error" in step_type or state == "FAILED":
        emit(f"{stamp()} {step_type} {state}: {compact(step)}", key=True)
