"""Turn `claude -p --output-format stream-json` (on stdin) into a readable,
committable Partdown/PartUp run log at <work_dir>/filtered.log.

Strips session IDs, raw base64 image payloads, and noisy init fields so
filtered.log is compact and safe to commit under logs/<run>/<id>.log.

Usage:
  python3 harness/stream_filter_claude.py <work_dir> < work/<run>/<id>_run/stream.jsonl
"""

import json
import os
import sys

work = sys.argv[1] if len(sys.argv) > 1 else "."
LOG = os.path.join(work, "filtered.log")
partup_cmds = 0
mcp_calls = 0
step_idx = 0


def emit(line: str, key: bool = False) -> None:
    with open(LOG, "a") as f:
        f.write(line + "\n")
    if key:
        print(line, flush=True)


for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    try:
        ev = json.loads(raw)
    except Exception:
        continue

    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        model = ev.get("model", "?")
        auth = ev.get("apiKeySource", "?")
        ver = ev.get("claude_code_version", "?")
        mcps = len(ev.get("mcp_servers") or [])
        emit(f"[init] driver=claude-code {ver} model={model} auth={auth} mcp_servers={mcps}", key=True)
    elif t == "assistant":
        for b in (ev.get("message") or {}).get("content", []):
            bt = b.get("type")
            if bt == "text":
                txt = " ".join((b.get("text") or "").split())
                if txt:
                    step_idx += 1
                    emit(f"[#{step_idx:03d}] chat: {txt[:240]}", key=True)
            elif bt == "tool_use":
                step_idx += 1
                name = b.get("name", "")
                inp = b.get("input") or {}
                if name.startswith("mcp__"):
                    mcp_calls += 1
                    emit(f"[#{step_idx:03d}] !! UNEXPECTED MCP {name}", key=True)
                elif name == "Bash":
                    cmd = " ".join((inp.get("command") or "").split())
                    if "partup" in cmd:
                        partup_cmds += 1
                        emit(f"[#{step_idx:03d}] partup #{partup_cmds}: {cmd[:180]}", key=True)
                    else:
                        emit(f"[#{step_idx:03d}] . Bash: {cmd[:140]}", key=False)
                elif name in ("Write", "Edit"):
                    path = os.path.basename(str(inp.get("file_path", "")))
                    emit(f"[#{step_idx:03d}] . {name}: {path}", key=False)
                elif name == "Read":
                    path = os.path.basename(str(inp.get("file_path", "")))
                    emit(f"[#{step_idx:03d}] . Read: {path}", key=False)
                else:
                    emit(f"[#{step_idx:03d}] . {name}", key=False)
    elif t == "user":
        for b in (ev.get("message") or {}).get("content", []):
            if b.get("type") == "tool_result":
                c = b.get("content", "")
                if isinstance(c, str):
                    txt = " ".join(c.split())
                elif isinstance(c, list):
                    parts = [
                        x.get("text", "")
                        for x in c
                        if isinstance(x, dict) and x.get("type") == "text"
                    ]
                    txt = " ".join(" ".join(parts).split())
                else:
                    txt = ""
                if not txt:
                    continue
                low = txt.lower()
                if any(
                    k in low
                    for k in (
                        "error",
                        "e_model",
                        "e_syntax",
                        "e_verify",
                        "invalid",
                        "warning",
                        "volume_mm3",
                        "delta_volume_mm3",
                        "\"ok\":true",
                        "\"ok\":false",
                    )
                ):
                    emit(f"[#{step_idx:03d}]   <- {txt[:220]}", key=False)
    elif t == "rate_limit_event":
        info = ev.get("rate_limit_info") or {}
        if info.get("status") == "rejected":
            emit(
                f"[quota] rejected rateLimitType={info.get('rateLimitType')} resetsAt={info.get('resetsAt')}",
                key=True,
            )
    elif t == "result":
        secs = (ev.get("duration_ms") or 0) // 1000
        turns = ev.get("num_turns", "?")
        usage = ev.get("usage") or {}
        in_tok = usage.get("input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        sub = ev.get("subtype", "?")
        emit(
            f"[RESULT] {sub} duration={secs}s turns={turns} in={in_tok} out={out_tok} partup_cmds={partup_cmds} mcp_calls={mcp_calls}",
            key=True,
        )
