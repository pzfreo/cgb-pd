#!/usr/bin/env python3
"""Filter OpenAI Codex CLI `--json` JSONL into a compact, committable log.

Reads stream.jsonl on stdin, writes a readable summary to `<work_dir>/filtered.log`
and echoes it to stdout, matching the structure of stream_filter_claude.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _compact(text: str, limit: int = 220) -> str:
    s = " ".join(str(text).split())
    return s[:limit] + ("..." if len(s) > limit else "")


def main() -> int:
    work_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    out_path = work_dir / "filtered.log"
    lines: list[str] = []

    step = 0
    partup_cmds = 0
    mcp_calls = 0
    in_tok = 0
    out_tok = 0
    turns = 0
    had_error = False

    lines.append("[init] driver=codex-cli auth=chatgpt-or-env mcp_servers=0")

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue

        etype = ev.get("type", "")
        if etype == "turn.completed":
            turns += 1
            u = ev.get("usage") or {}
            in_tok += int(u.get("input_tokens") or 0)
            out_tok += int(u.get("output_tokens") or 0)
        elif etype in ("error", "turn.failed"):
            had_error = True
            lines.append(f"[ERROR] {_compact(ev.get('message') or ev)}")
        elif etype == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type", "")
            step += 1
            if itype == "agent_message":
                lines.append(f"[#{step:03d}] chat: {_compact(item.get('text', ''), 260)}")
            elif itype == "command_execution":
                cmd = item.get("command", "")
                if "partup" in cmd:
                    partup_cmds += 1
                    lines.append(f"[#{step:03d}] partup #{partup_cmds}: {_compact(cmd, 180)}")
                else:
                    lines.append(f"[#{step:03d}] . Bash: {_compact(cmd, 160)}")
                out = (item.get("aggregated_output") or "").strip()
                rc = item.get("exit_code")
                if out:
                    prefix = f"rc={rc} " if rc not in (None, 0) else ""
                    lines.append(f"[#{step:03d}]   <- {prefix}{_compact(out, 220)}")
            elif itype == "file_change":
                changes = item.get("changes") or []
                paths = ", ".join(str(c.get("path", "")) for c in changes[:4])
                lines.append(f"[#{step:03d}] . FileChange: {paths}")
            elif itype == "mcp_tool_call":
                mcp_calls += 1
                lines.append(f"[#{step:03d}] ! MCP: {_compact(item, 180)}")
            elif itype == "error":
                had_error = True
                lines.append(f"[#{step:03d}] ! ERROR: {_compact(item.get('message', item), 220)}")

    status = "error" if had_error else "success"
    lines.append(
        f"[RESULT] {status} turns={turns} in={in_tok} out={out_tok} "
        f"partup_cmds={partup_cmds} mcp_calls={mcp_calls}"
    )

    body = "\n".join(lines) + "\n"
    out_path.write_text(body, encoding="utf-8")
    sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
