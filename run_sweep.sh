#!/usr/bin/env bash
# Run a list of CADGenBench generation fixtures through Agy + Partdown + PartUp,
# optionally in parallel, and collect results into the submission layout:
#   results/<run_name>/<id>/output.step
#   results/<run_name>/<id>/model.part
#
# Usage:
#   ./run_sweep.sh <fixtures_file> <run_name> [model] [jobs] [partup_bin]
#
#   fixtures_file : one fixture id per line (# comments and blanks ignored)
#   run_name      : names the work/, results/, and logs/ subdirectory
#   model         : agy model id (default: gemini-4-neon-high; run `agy models`)
#   jobs          : concurrent fixtures (default: 4)
#   partup_bin    : path to partup executable (default: .partup/bin/partup, else PATH)
#
# CGB_ALTERNATE_OF=<run>[,<run_b>] ./run_sweep.sh ... builds the second reading of each edit that
# <run> (or an agreeing <run>,<run_b> pair) found two for, and skips the rest. Review it with
# tools/blind_review.py --alternate-run (composable with --tiebreak-run).
#
# Watch one fixture live:
#   tail -n0 -f work/<run>/<id>_run/stream.jsonl | python3 harness/stream_filter_agy.py work/<run>/<id>_run
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

# ---- single-fixture worker (invoked by parallel fan-out below) ----
if [[ "${1:-}" == "--one" ]]; then
  fid="$2"; RUN="$3"; MODEL="$4"; PARTUP_BIN="$5"
  WORKROOT="$HERE/work/$RUN"; RESULTS="$HERE/results/$RUN"
  IN="$WORKROOT/${fid}_in"; WORK="$WORKROOT/${fid}_run"
  mkdir -p "$WORKROOT" "$RESULTS/$fid"

  case "$MODEL" in
    claude-*)
      DRIVER="run_fixture_claude.sh"
      FILTER="stream_filter_claude.py"
      if [[ "${CGB_DISABLE_QUOTA_GATE:-0}" != "1" && "${CGB_CLAUDE_USE_API_KEY:-0}" != "1" ]]; then
        "$HERE/harness/quota_gate_claude.sh" "$fid" "$WORKROOT" >> "$WORKROOT/quota_gate.log" 2>&1
      fi
      ;;
    gpt-*|o3*|o4*)
      DRIVER="run_fixture_codex.sh"
      FILTER="stream_filter_codex.py"
      ;;
    *)
      DRIVER="run_fixture_agy.sh"
      FILTER="stream_filter_agy.py"
      ;;
  esac

  echo "[$fid] start"
  CACHE_DIR="$HERE/.fixture_cache/$fid"
  if [[ ! -d "$CACHE_DIR" ]]; then
    EXISTING_IN="$(find "$HERE/work" -maxdepth 2 -type d -name "${fid}_in" 2>/dev/null | head -n1 || true)"
    if [[ -n "$EXISTING_IN" && -d "$EXISTING_IN" ]]; then
      mkdir -p "$HERE/.fixture_cache"
      TMP_CACHE="$HERE/.fixture_cache/.tmp.${fid}.$$"
      rm -rf "$TMP_CACHE"
      cp -a "$EXISTING_IN" "$TMP_CACHE"
      mv "$TMP_CACHE" "$CACHE_DIR" 2>/dev/null || rm -rf "$TMP_CACHE"
    fi
  fi
  if [[ -d "$CACHE_DIR" ]]; then
    rm -rf "$IN"
    cp -a "$CACHE_DIR" "$IN"
    echo "cached from $CACHE_DIR" > "$WORKROOT/${fid}.fetch.log"
  else
    if ! uv run --with huggingface_hub python "$HERE/harness/fetch_fixture.py" "$fid" "$IN" \
          > "$WORKROOT/${fid}.fetch.log" 2>&1; then
      echo "[$fid] FETCH FAILED (see work/$RUN/${fid}.fetch.log)"
      exit 0
    fi
    mkdir -p "$HERE/.fixture_cache"
    TMP_CACHE="$HERE/.fixture_cache/.tmp.${fid}.$$"
    rm -rf "$TMP_CACHE"
    cp -a "$IN" "$TMP_CACHE"
    mv "$TMP_CACHE" "$CACHE_DIR" 2>/dev/null || rm -rf "$TMP_CACHE"
  fi

  # Building another run's second reading: hand it over outside $IN, which feeds the input cache.
  unset CGB_ALTERNATE_READING
  if [[ -n "${CGB_ALTERNATE_OF:-}" ]]; then
    ALT_DIRS=""
    IFS=',' read -r -a _alt_parts <<< "$CGB_ALTERNATE_OF"
    for _ap in "${_alt_parts[@]}"; do
      [[ -n "$_ap" ]] || continue
      ALT_DIRS="${ALT_DIRS:+$ALT_DIRS,}$HERE/results/$(basename "$_ap")"
    done
    export CGB_ALTERNATE_READING="$WORKROOT/${fid}.reading.txt"
    if ! python3 "$HERE/harness/readings.py" alternate "$ALT_DIRS" "$fid" > "$CGB_ALTERNATE_READING"; then
      echo "[$fid] no second reading in $CGB_ALTERNATE_OF"
      exit 0
    fi
  fi

  # A rerun of the same name keeps its work dir; do not read the last attempt's answers.
  rm -f "$WORK/readings.json" "$WORK/alternate_rejected.txt" \
        "$RESULTS/$fid/readings.json" "$RESULTS/$fid/alternate_rejected.txt"
  "$HERE/harness/$DRIVER" "$IN" "$WORK" "$MODEL" "$PARTUP_BIN" \
        > "$WORKROOT/${fid}.driver.log" 2>&1 || echo "[$fid] $DRIVER returned nonzero"

  # Save a readable, committable run log as verification evidence.
  if [[ -f "$WORK/stream.jsonl" ]]; then
    mkdir -p "$HERE/logs/$RUN"
    rm -f "$WORK/filtered.log"
    python3 "$HERE/harness/$FILTER" "$WORK" < "$WORK/stream.jsonl" >/dev/null 2>&1 || true
    [[ -f "$WORK/filtered.log" ]] && cp "$WORK/filtered.log" "$HERE/logs/$RUN/${fid}.log"
  fi
  for pfile in "$WORK"/*.part; do
    [[ -f "$pfile" ]] || continue
    bname="$(basename "$pfile")"
    [[ "$bname" == "model.good.part" ]] && continue
    cp "$pfile" "$RESULTS/$fid/$bname"
  done
  [[ -f "$WORK/readings.json" ]] && cp "$WORK/readings.json" "$RESULTS/$fid/readings.json"
  if [[ -f "$WORK/alternate_rejected.txt" ]]; then
    # output.step / model.part may still be the unedited baseline, so it is not a candidate.
    cp "$WORK/alternate_rejected.txt" "$RESULTS/$fid/alternate_rejected.txt"
    rm -f "$RESULTS/$fid/output.step" "$RESULTS/$fid"/*.part
    echo "[$fid] second reading rejected (see results/$RUN/$fid/alternate_rejected.txt)"
  elif [[ -f "$WORK/output.step" ]]; then
    cp "$WORK/output.step" "$RESULTS/$fid/output.step"
    echo "[$fid] DONE ($(wc -c < "$WORK/output.step" | tr -d ' ') bytes)"
  else
    echo "[$fid] MISSING output.step"
  fi
  exit 0
fi

# ---- sweep driver ----
LIST="${1:?fixtures list file (one id per line)}"
RUN="${2:?run name}"
MODEL="${3:-gemini-4-neon-high}"
JOBS="${4:-4}"
PARTUP_BIN="${5:-}"

[[ -f "$LIST" ]] || { echo "ERROR: fixtures file not found: $LIST" >&2; exit 1; }
command -v uv  >/dev/null || { echo "ERROR: 'uv' not on PATH" >&2; exit 1; }
command -v jq  >/dev/null || { echo "ERROR: 'jq' not on PATH" >&2; exit 1; }

if [[ -z "$PARTUP_BIN" ]]; then
  if [[ -x "$HERE/.partup/bin/partup" ]]; then
    PARTUP_BIN="$HERE/.partup/bin/partup"
  else
    PARTUP_BIN="$(command -v partup || true)"
  fi
fi
[[ -n "$PARTUP_BIN" && -x "$PARTUP_BIN" ]] || {
  echo "ERROR: partup binary not found. Run tools/install_partup.sh --sync-ref first." >&2
  exit 1
}
PARTUP_BIN="$(cd "$(dirname "$PARTUP_BIN")" && pwd)/$(basename "$PARTUP_BIN")"

# Route driver + normalize model + effort for provenance.
MODEL_CLEAN="${MODEL#agy/}"
REASONING_EFFORT="model-default"
MODEL_ID="$MODEL_CLEAN"
MODEL_PASS="$MODEL_CLEAN"
case "$MODEL_CLEAN" in
  claude-*)
    AGENT_DRIVER="claude-code"
    AGENT_MODE="single-turn-quota-resumable"
    case "$MODEL_CLEAN" in
      *:*) REASONING_EFFORT="${MODEL_CLEAN##*:}"; MODEL_ID="${MODEL_CLEAN%%:*}" ;;
    esac
    MODEL_PASS="$MODEL_CLEAN"
    CLAUDE_BIN="$(command -v claude 2>/dev/null || true)"
    [[ -z "$CLAUDE_BIN" && -x "$HOME/.local/bin/claude" ]] && CLAUDE_BIN="$HOME/.local/bin/claude"
    [[ -n "$CLAUDE_BIN" && -x "$CLAUDE_BIN" ]] || {
      echo "ERROR: 'claude' (Claude Code) not found on PATH or ~/.local/bin/claude" >&2
      exit 1
    }
    DRIVER_VERSION="$("$CLAUDE_BIN" --version 2>/dev/null | head -n1 | tr -d '\r' || echo unknown)"
    CREDENTIAL_SOURCE="$([[ "${CGB_CLAUDE_USE_API_KEY:-0}" == "1" ]] && echo "anthropic-api-key" || echo "claude-subscription")"
    ;;
  gpt-*|o3*|o4*)
    AGENT_DRIVER="codex-cli"
    AGENT_MODE="single-turn-codex-exec"
    case "$MODEL_CLEAN" in
      *:*) REASONING_EFFORT="${MODEL_CLEAN##*:}"; MODEL_ID="${MODEL_CLEAN%%:*}" ;;
    esac
    MODEL_PASS="$MODEL_CLEAN"
    command -v codex >/dev/null || { echo "ERROR: 'codex' CLI not found on PATH" >&2; exit 1; }
    DRIVER_VERSION="$(codex --version 2>/dev/null | head -n1 | tr -d '\r' || echo unknown)"
    CREDENTIAL_SOURCE="codex-login"
    ;;
  *)
    AGENT_DRIVER="antigravity-cli"
    AGENT_MODE="plan-then-accept-edits"
    command -v agy >/dev/null || { echo "ERROR: 'agy' not on PATH" >&2; exit 1; }
    case "$MODEL_CLEAN" in
      *:*) REASONING_EFFORT="${MODEL_CLEAN##*:}"; MODEL_ID="${MODEL_CLEAN%%:*}-$REASONING_EFFORT" ;;
      *-xhigh)  REASONING_EFFORT="xhigh" ;;
      *-low)    REASONING_EFFORT="low" ;;
      *-medium) REASONING_EFFORT="medium" ;;
      *-high)   REASONING_EFFORT="high" ;;
      *-max)    REASONING_EFFORT="max" ;;
    esac
    MODEL_PASS="$MODEL_ID"
    DRIVER_VERSION="$(agy --version 2>/dev/null | head -n1 | tr -d '\r' || echo unknown)"
    CREDENTIAL_SOURCE="google-antigravity"
    ;;
esac

RAW_FIXES="$(sed 's/#.*//' "$LIST" | awk 'NF{print $1}')"
raw_n="$(printf '%s\n' "$RAW_FIXES" | awk 'NF{c++} END{print c+0}')"
(( raw_n > 0 )) || { echo "ERROR: no fixture ids in $LIST" >&2; exit 1; }
FIXES="$RAW_FIXES"

# CGB_ALTERNATE_OF=<run>[,<run_b>]: build the second reading of each edit that needs one.
export CGB_ALTERNATE_OF="${CGB_ALTERNATE_OF:-}"
ALT_META_JSON="null"
if [[ -n "$CGB_ALTERNATE_OF" ]]; then
  ALT_NAMES=()
  ALT_DIRS=""
  IFS=',' read -r -a _alt_parts <<< "$CGB_ALTERNATE_OF"
  for _ap in "${_alt_parts[@]}"; do
    [[ -n "$_ap" ]] || continue
    _aname="$(basename "$_ap")"
    [[ -d "$HERE/results/$_aname" ]] || { echo "ERROR: no results/$_aname" >&2; exit 1; }
    [[ "$_aname" != "$RUN" ]] || { echo "ERROR: CGB_ALTERNATE_OF includes this run ($RUN)" >&2; exit 1; }
    ALT_NAMES+=("$_aname")
    ALT_DIRS="${ALT_DIRS:+$ALT_DIRS,}$HERE/results/$_aname"
  done
  (( ${#ALT_NAMES[@]} > 0 )) || { echo "ERROR: invalid CGB_ALTERNATE_OF" >&2; exit 1; }
  CGB_ALTERNATE_OF="$(IFS=','; echo "${ALT_NAMES[*]}")"
  export CGB_ALTERNATE_OF
  if (( ${#ALT_NAMES[@]} == 1 )); then
    ALT_META_JSON="\"${ALT_NAMES[0]}\""
  else
    ALT_META_JSON="[$(printf '"%s",' "${ALT_NAMES[@]}" | sed 's/,$//')]"
  fi
  # shellcheck disable=SC2086
  FIXES="$(python3 "$HERE/harness/readings.py" list --partup "$PARTUP_BIN" "$ALT_DIRS" $RAW_FIXES)"
fi
n="$(printf '%s\n' "$FIXES" | awk 'NF{c++} END{print c+0}')"

mkdir -p "$HERE/results/$RUN" "$HERE/work/$RUN"

# ---- provenance stamp ----
GIT_COMMIT="$(git -C "$HERE" rev-parse HEAD 2>/dev/null || echo unknown)"
GIT_BRANCH="$(git -C "$HERE" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
GIT_DIRTY=false
if [[ -n "$(git -C "$HERE" status --porcelain 2>/dev/null)" ]]; then
  GIT_DIRTY=true
  git -C "$HERE" diff HEAD > "$HERE/results/$RUN/uncommitted.patch" 2>/dev/null || true
fi
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
PARTUP_VERSION="$("$PARTUP_BIN" --version 2>/dev/null | awk '{print $NF}' || echo unknown)"
PARTUP_SHA256="$(shasum -a 256 "$PARTUP_BIN" | awk '{print $1}')"
PARTUP_GIT_COMMIT="unknown"
if [[ -f "$HERE/.partup/partup_meta.json" ]]; then
  META_SHA="$(jq -r '.binary_sha256 // ""' "$HERE/.partup/partup_meta.json" 2>/dev/null || true)"
  if [[ "$META_SHA" == "$PARTUP_SHA256" ]]; then
    PARTUP_GIT_COMMIT="$(jq -r '.partup_git_commit // "unknown"' "$HERE/.partup/partup_meta.json" 2>/dev/null || echo unknown)"
  fi
fi
REF_COMMIT="unknown"
if [[ -f "$HERE/reference/PROVENANCE.json" ]]; then
  REF_COMMIT="$(jq -r '.source_commit // "unknown"' "$HERE/reference/PROVENANCE.json" 2>/dev/null || echo unknown)"
fi

# ---- isolate MCP servers during sweep so Partdown/PartUp cannot leak into build123d ----
DISABLED_MCPS=()
restore_mcps() {
  local srv
  for srv in "${DISABLED_MCPS[@]:-}"; do
    [[ -n "$srv" ]] || continue
    agy mcp enable "$srv" >/dev/null 2>&1 || true
  done
}
trap restore_mcps EXIT

if [[ "$AGENT_DRIVER" == "antigravity-cli" ]]; then
  while IFS= read -r srv; do
    [[ -n "$srv" ]] || continue
    echo "temporarily disabling agy MCP server '$srv' for pure Partdown/PartUp isolation (will restore on exit)"
    if agy mcp disable "$srv" >/dev/null 2>&1; then
      DISABLED_MCPS+=("$srv")
    else
      echo "WARNING: failed to disable MCP server '$srv'" >&2
    fi
  done < <(agy mcp list 2>/dev/null | awk 'NR>1 && $3=="enabled" {print $1}')
fi

FIX_JSON="$(printf '%s\n' "$FIXES" | awk 'NF{if(c++)printf ",";printf "\"%s\"",$0}')"
DISABLED_JSON="$(printf '%s\n' "${DISABLED_MCPS[@]:-}" | awk 'NF{if(c++)printf ",";printf "\"%s\"",$0}')"

TASK_FAMILY="generation"
if [[ -n "$CGB_ALTERNATE_OF" ]]; then
  TASK_FAMILY="editing"
elif ! grep -qvE '^2[0-9]{2}$' <<<"$FIXES"; then
  TASK_FAMILY="editing"
elif grep -qE '^2[0-9]{2}$' <<<"$FIXES"; then
  TASK_FAMILY="mixed"
fi

cat > "$HERE/results/$RUN/run_meta.json" <<JSON
{
  "run": "$RUN",
  "timestamp_utc": "$TS",
  "task_family": "$TASK_FAMILY",
  "model": "$MODEL_ID",
  "reasoning_effort": "$REASONING_EFFORT",
  "agent_driver": "$AGENT_DRIVER",
  "driver_cli_version": "$DRIVER_VERSION",
  "credential_source": "$CREDENTIAL_SOURCE",
  "agent_mode": "$AGENT_MODE",
  "cad_stack": "partdown-partup",
  "partup_version": "$PARTUP_VERSION",
  "partup_git_commit": "$PARTUP_GIT_COMMIT",
  "partup_binary_sha256": "$PARTUP_SHA256",
  "partup_bin": "$PARTUP_BIN",
  "reference_commit": "$REF_COMMIT",
  "mcp_servers_disabled_during_sweep": [$DISABLED_JSON],
  "git_commit": "$GIT_COMMIT",
  "git_branch": "$GIT_BRANCH",
  "git_dirty": $GIT_DIRTY,
  "alternate_of": $ALT_META_JSON,
  "fixture_list": "$LIST",
  "fixtures": [$FIX_JSON]
}
JSON

if (( n == 0 )); then
  echo "no edit in $CGB_ALTERNATE_OF needs a second reading; wrote results/$RUN/run_meta.json (0 fixtures)"
  exit 0
fi

[[ "$GIT_DIRTY" == true ]] && echo "WARNING: working tree dirty — run_meta records git_dirty=true (+ uncommitted.patch). Commit for clean provenance."

EDIT_MAX_JOBS="${CGB_EDIT_MAX_JOBS:-3}"
if [[ "$TASK_FAMILY" == "editing" ]] && (( JOBS > EDIT_MAX_JOBS )); then
  echo "editing-only sweep: capping parallel jobs $JOBS -> $EDIT_MAX_JOBS (set CGB_EDIT_MAX_JOBS to override)"
  JOBS="$EDIT_MAX_JOBS"
fi

RUN_ORDER="$FIXES"
if [[ "${CGB_NO_LPT:-0}" != "1" ]]; then
  RUN_ORDER="$(python3 -c '
import pathlib, sys
root = pathlib.Path(sys.argv[1])
fids = [ln.strip() for ln in sys.stdin if ln.strip()]
def weight(fid: str):
    is_edit = 1 if (fid.isdigit() and int(fid) >= 200) else 0
    sz = 0
    cand = root / ".fixture_cache" / fid / "input.step"
    if cand.exists():
        sz = cand.stat().st_size
    else:
        for p in (root / "work").glob(f"*/{fid}_in/input.step"):
            sz = max(sz, p.stat().st_size)
            break
    return (is_edit, sz, int(fid) if fid.isdigit() else 0)
for fid in sorted(fids, key=weight, reverse=True):
    print(fid)
' "$HERE" <<< "$FIXES")"
fi

echo "sweep '$RUN': $n fixtures, $JOBS in parallel, driver=$AGENT_DRIVER ($DRIVER_VERSION), model=$MODEL_ID, effort=$REASONING_EFFORT, partup=$PARTUP_VERSION@$PARTUP_GIT_COMMIT"
echo "provenance: $GIT_COMMIT ($GIT_BRANCH, dirty=$GIT_DIRTY) -> results/$RUN/run_meta.json"
echo

printf '%s\n' "$RUN_ORDER" | xargs -P "$JOBS" -I{} bash "$HERE/run_sweep.sh" --one {} "$RUN" "$MODEL_PASS" "$PARTUP_BIN"

echo
collected="$(find "$HERE/results/$RUN" -name output.step 2>/dev/null | wc -l | tr -d ' ')"
echo "sweep '$RUN' done: $collected/$n output.step collected"
echo "package:"
echo "  uv run --python 3.12 --with build123d-mcp==0.3.90 --with trimesh --with scipy \\"
echo "    python package_submission.py results/$RUN --zip"
