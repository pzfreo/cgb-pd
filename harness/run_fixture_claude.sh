#!/usr/bin/env bash
# Run one CADGenBench fixture (generation or editing) through Claude Code CLI
# using Partdown + PartUp (zero MCP servers, zero CAD plugins, no gateway).
#
# Supports Claude subscription quota pause/resume (automatically unsets
# ANTHROPIC_API_KEY unless CGB_CLAUDE_USE_API_KEY=1 is set).
#
# Usage:
#   harness/run_fixture_claude.sh <fixture_input_dir> <work_dir> [model] [partup_bin]
#
#   model: e.g. claude-opus-5-6:medium (optional :effort suffix -> --effort <level>)
set -euo pipefail

FIX="${1:?fixture input dir}"
WORK="${2:?work dir}"
MODEL="${3:-claude-opus-5-6:medium}"
PARTUP_BIN="${4:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HERE/.." && pwd)"

if [[ -z "$PARTUP_BIN" ]]; then
  if [[ -x "$REPO_ROOT/.partup/bin/partup" ]]; then
    PARTUP_BIN="$REPO_ROOT/.partup/bin/partup"
  else
    PARTUP_BIN="$(command -v partup || true)"
  fi
fi
[[ -n "$PARTUP_BIN" && -x "$PARTUP_BIN" ]] || {
  echo "ERROR: partup binary not found; run tools/install_partup.sh first" >&2
  exit 1
}
PARTUP_BIN="$(cd "$(dirname "$PARTUP_BIN")" && pwd)/$(basename "$PARTUP_BIN")"
PARTUP_DIR="$(dirname "$PARTUP_BIN")"

CLAUDE_BIN="$(command -v claude 2>/dev/null || true)"
if [[ -z "$CLAUDE_BIN" && -x "$HOME/.local/bin/claude" ]]; then
  CLAUDE_BIN="$HOME/.local/bin/claude"
fi
[[ -n "$CLAUDE_BIN" && -x "$CLAUDE_BIN" ]] || {
  echo "ERROR: 'claude' (Claude Code) not found on PATH or ~/.local/bin/claude" >&2
  exit 1
}
command -v jq >/dev/null || { echo "ERROR: 'jq' not on PATH" >&2; exit 1; }

# Default to Claude subscription login so sweeps don't accidentally bill ANTHROPIC_API_KEY.
# Set CGB_CLAUDE_USE_API_KEY=1 to explicitly use ANTHROPIC_API_KEY instead.
if [[ "${CGB_CLAUDE_USE_API_KEY:-0}" != "1" ]]; then
  unset ANTHROPIC_API_KEY
fi

MODEL_EFFORT=""
case "$MODEL" in
  *:*) MODEL_EFFORT="${MODEL##*:}"; MODEL="${MODEL%%:*}" ;;
esac
EFFORT_ARGS=()
[[ -n "$MODEL_EFFORT" ]] && EFFORT_ARGS=(--effort "$MODEL_EFFORT")

# Keep each conversation outside the repository so it cannot discover prior
# attempts for the same fixture. Mirror all artifacts back on exit.
REAL_WORK="$WORK"
mkdir -p "$REAL_WORK"
REAL_WORK="$(cd "$REAL_WORK" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/cgb_pd_fixture.XXXXXX")"
HELD_RESUME_LOCK=""
cleanup() {
  if [[ -n "$HELD_RESUME_LOCK" ]]; then
    rm -f "$HELD_RESUME_LOCK/pid" 2>/dev/null || true
    rmdir "$HELD_RESUME_LOCK" 2>/dev/null || true
  fi
  rm -rf "$WORK/reference" "$WORK/_scratch" 2>/dev/null || true
  cp -a "$WORK"/. "$REAL_WORK"/ 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ -f "$FIX/description.yaml" ]] && cp "$FIX/description.yaml" "$WORK"/
if [[ -d "$REPO_ROOT/reference" ]]; then
  cp -R "$REPO_ROOT/reference" "$WORK/reference"
fi

OUT="$WORK/output.step"
printf '%s\n' '{"mcpServers":{}}' > "$WORK/mcp_config.json"

if [[ -f "$FIX/edit_description.txt" ]]; then
  TASK="editing"
  cp "$FIX/edit_description.txt" "$WORK"/
  [[ -f "$FIX/input.step" ]] || { echo "ERROR: no input.step found in $FIX" >&2; exit 1; }
  cp "$FIX/input.step" "$WORK"/
  [[ -f "$FIX/input.mesh.npz" ]] && cp "$FIX/input.mesh.npz" "$WORK"/
  [[ -d "$FIX/renders" ]] && cp -R "$FIX/renders" "$WORK"/

  python3 - "$HERE/prompt_editing.txt" "$FIX/edit_description.txt" "$OUT" "$PARTUP_BIN" > "$WORK/prompt.txt" <<'PY'
import pathlib, sys
template = pathlib.Path(sys.argv[1]).read_text()
edit_desc = pathlib.Path(sys.argv[2]).read_text().strip()
out_path, partup_bin = sys.argv[3], sys.argv[4]
text = (
    template
    .replace("{EDIT}", edit_desc)
    .replace("{OUTPUT}", out_path)
    .replace("{PARTUP}", partup_bin)
)
sys.stdout.write(text)
PY
  INPUT_SUMMARY="input.step + renders/ + edit_description.txt"
else
  TASK="generation"
  DRAWING_LIST=()
  for img in "$FIX"/input*.png; do
    [[ -f "$img" ]] || continue
    cp "$img" "$WORK"/
    DRAWING_LIST+=("$(basename "$img")")
  done
  [[ ${#DRAWING_LIST[@]} -gt 0 ]] || { echo "ERROR: no input*.png found in $FIX" >&2; exit 1; }
  DRAWINGS_TEXT="$(printf '%s, ' "${DRAWING_LIST[@]}")"
  DRAWINGS_TEXT="${DRAWINGS_TEXT%, }"

  python3 - "$HERE/prompt_generation.txt" "$OUT" "$DRAWINGS_TEXT" "$PARTUP_BIN" > "$WORK/prompt.txt" <<'PY'
import pathlib, sys
template = pathlib.Path(sys.argv[1]).read_text()
out_path, drawings, partup_bin = sys.argv[2], sys.argv[3], sys.argv[4]
text = (
    template
    .replace("{OUTPUT}", out_path)
    .replace("{DRAWINGS}", drawings)
    .replace("{PARTUP}", partup_bin)
)
sys.stdout.write(text)
PY
  INPUT_SUMMARY="$DRAWINGS_TEXT"
fi

AUTH_DESC="$([[ "${CGB_CLAUDE_USE_API_KEY:-0}" == "1" ]] && echo "anthropic-api-key" || echo "claude-subscription")"
echo "fixture: $FIX  ($TASK)"
echo "work:    $WORK"
echo "model:   $MODEL    effort: ${MODEL_EFFORT:-model default}    driver: claude $("$CLAUDE_BIN" --version 2>/dev/null | head -n1 || echo unknown) ($AUTH_DESC)"
echo "partup:  $("$PARTUP_BIN" --version 2>/dev/null || echo unknown) ($PARTUP_BIN)"
echo "inputs:  $INPUT_SUMMARY"
echo "mode:    single-turn-quota-resumable (strict zero-MCP, zero-plugin Partdown/PartUp isolation)"

export PATH="$PARTUP_DIR:$PATH"
cd "$WORK"

TOOL_NOTE="Workspace: $WORK. Use your Read tool to inspect drawing/render PNGs and reference/*.md files, Write/Edit to author model.part, and Bash to run $PARTUP_BIN. Follow every rule below strictly."
BASE_PROMPT="$TOOL_NOTE

$(< prompt.txt)"

quota_reset_epoch() {
  jq -r '
    select(.type == "rate_limit_event" and .rate_limit_info.status == "rejected")
    | .rate_limit_info.resetsAt // 0
  ' "$1" 2>/dev/null | tail -n1
}

quota_rejected() {
  local reset
  reset="$(quota_reset_epoch "$1")"
  [[ "$reset" =~ ^[0-9]+$ && "$reset" -gt 0 ]] || grep -q "You've hit your session limit" "$1"
}

# Space simultaneous resumes from a parallel sweep.
quota_resume_gate() {
  local root lock owner next now delay spacing
  root="$(dirname "$REAL_WORK")"
  lock="$root/.claude_quota_resume_lock"
  spacing="${CGB_QUOTA_RESUME_SPACING_SECONDS:-5}"
  [[ "$spacing" =~ ^[0-9]+$ ]] || spacing=5
  while ! mkdir "$lock" 2>/dev/null; do
    owner="$(cat "$lock/pid" 2>/dev/null || true)"
    if [[ "$owner" =~ ^[0-9]+$ ]] && ! kill -0 "$owner" 2>/dev/null; then
      rm -f "$lock/pid" 2>/dev/null || true
      rmdir "$lock" 2>/dev/null || true
      continue
    fi
    sleep 1
  done
  HELD_RESUME_LOCK="$lock"
  printf '%s\n' "$$" > "$lock/pid"
  next="$(cat "$root/.claude_quota_next_resume" 2>/dev/null || echo 0)"
  now="$(date +%s)"
  [[ "$next" =~ ^[0-9]+$ ]] || next=0
  delay=$((next - now))
  (( delay > 0 )) && sleep "$delay"
  now="$(date +%s)"
  printf '%s\n' "$((now + spacing))" > "$root/.claude_quota_next_resume"
  rm -f "$lock/pid"
  rmdir "$lock"
  HELD_RESUME_LOCK=""
}

wait_for_quota_reset() {
  local reset target now remaining step grace probe_every next_probe
  reset="$1"
  grace="${CGB_QUOTA_RESET_GRACE_SECONDS:-5}"
  [[ "$grace" =~ ^[0-9]+$ ]] || grace=5
  now="$(date +%s)"
  if [[ ! "$reset" =~ ^[0-9]+$ ]]; then
    reset=$((now + 60))
  elif (( reset < now )); then
    reset=$now
  fi
  target=$((reset + grace))
  probe_every="${CGB_QUOTA_PROBE_SECONDS:-600}"
  [[ "$probe_every" =~ ^[0-9]+$ ]] || probe_every=600
  next_probe=$(( $(date +%s) + probe_every ))
  while true; do
    now="$(date +%s)"
    remaining=$((target - now))
    (( remaining <= 0 )) && break
    if (( remaining > probe_every && now >= next_probe )); then
      next_probe=$((now + probe_every))
      if "$CLAUDE_BIN" -p "Reply with: ok" --model "$MODEL" --output-format stream-json --verbose \
           --disable-slash-commands --setting-sources "" --strict-mcp-config --mcp-config mcp_config.json \
           > quota_probe.jsonl 2>&1 && ! quota_rejected quota_probe.jsonl; then
        echo "quota probe allowed: resuming before the scheduled reset"
        break
      fi
    fi
    step=$remaining
    (( step > 60 )) && step=60
    echo "quota wait: ${remaining}s until retry; fixture workspace retained"
    cp -a "$WORK"/. "$REAL_WORK"/ 2>/dev/null || true
    sleep "$step"
  done
  quota_resume_gate
}

CLAUDE_ARGS=(
  --model "$MODEL"
  ${EFFORT_ARGS[@]+"${EFFORT_ARGS[@]}"}
  --output-format stream-json --verbose
  --setting-sources ""
  --mcp-config mcp_config.json
  --strict-mcp-config
  --dangerously-skip-permissions
  --disable-slash-commands
  --tools "Read,Write,Edit,Bash,Glob,Grep"
  --allowedTools "Read,Write,Edit,Bash,Glob,Grep"
)

: > stream.jsonl
SESSION_ID=""
ATTEMPT=1

claude_reported_success() {
  jq -e 'select(.type == "result" and .subtype == "success" and ((.is_error // false) == false))' "$1" >/dev/null 2>&1
}

run_claude_turn() {
  local turn_name="$1" turn_prompt="$2" attempt_log claude_rc reset_epoch
  while true; do
    attempt_log="attempt.${ATTEMPT}.${turn_name}.stream.jsonl"
    set +e
    if [[ -z "$SESSION_ID" ]]; then
      "$CLAUDE_BIN" -p "$turn_prompt" "${CLAUDE_ARGS[@]}" > "$attempt_log" 2>&1
    else
      "$CLAUDE_BIN" -p "$turn_prompt" --resume "$SESSION_ID" "${CLAUDE_ARGS[@]}" > "$attempt_log" 2>&1
    fi
    claude_rc=$?
    set -e

    cat "$attempt_log" >> stream.jsonl
    if [[ -z "$SESSION_ID" ]]; then
      SESSION_ID="$(jq -r 'select(.session_id? | type == "string") | .session_id' "$attempt_log" 2>/dev/null | head -n1)"
      [[ "$SESSION_ID" != "null" ]] || SESSION_ID=""
    fi

    if quota_rejected "$attempt_log"; then
      [[ -n "$SESSION_ID" ]] || { echo "ERROR: quota rejection arrived without a resumable Claude session id"; return 1; }
      reset_epoch="$(quota_reset_epoch "$attempt_log")"
      echo "quota rejected: retaining fixture workspace and Claude conversation $SESSION_ID"
      wait_for_quota_reset "$reset_epoch"
      turn_prompt="Subscription quota interrupted the $turn_name turn. Continue exactly where you stopped in $WORK and complete the Partdown build/verification until a clean STEP exists at $OUT."
      ATTEMPT=$((ATTEMPT + 1))
      continue
    fi

    if (( claude_rc != 0 )) && ! claude_reported_success "$attempt_log"; then
      echo "ERROR: Claude $turn_name turn exited $claude_rc without a successful terminal event"
      return "$claude_rc"
    fi
    if (( claude_rc != 0 )); then
      echo "WARNING: Claude $turn_name turn exited $claude_rc despite a successful terminal event; accepting transcript result"
    fi
    rm -f "$attempt_log"
    ATTEMPT=$((ATTEMPT + 1))
    return 0
  done
}

run_claude_turn "main" "$BASE_PROMPT" || exit $?

# Audit that no MCP tool calls leaked into the session.
MCP_CALL_COUNT="$(jq -s '[.[] | select(.type == "assistant") | .message.content[]? | select(.type == "tool_use" and ((.name // "") | startswith("mcp__")))] | length' stream.jsonl 2>/dev/null || echo 0)"
if [[ "$MCP_CALL_COUNT" != "0" ]]; then
  echo "WARNING: detected $MCP_CALL_COUNT unexpected MCP tool call(s) in stream.jsonl"
fi

echo
if [[ -f "$OUT" ]]; then
  echo "output.step produced ($(wc -c < "$OUT" | tr -d ' ') bytes)"
else
  echo "NO output.step — see stream.jsonl"
fi
if [[ -f "$WORK/model.part" ]]; then
  echo "model.part saved ($(wc -l < "$WORK/model.part" | tr -d ' ') lines)"
fi
