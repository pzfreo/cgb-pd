#!/usr/bin/env bash
# Run one CADGenBench generation fixture through Google Antigravity CLI (agy)
# using Partdown + PartUp (no build123d MCP, no gateway).
#
# Each fixture uses two headless turns in one conversation:
#   1. read-only Plan mode inspects the engineering drawing(s) and Partdown
#      reference docs and commits to a dimension table + construction plan;
#   2. accept-edits mode resumes that conversation, writes model.part, iterates
#      with `partup check` / `partup info` / `partup render` / `partup build`,
#      and produces a clean STEP at output.step.
#
# Usage:
#   harness/run_fixture_agy.sh <fixture_input_dir> <work_dir> [model] [partup_bin]
set -euo pipefail

FIX="${1:?fixture input dir}"
WORK="${2:?work dir}"
MODEL="${3:-gemini-4-neon-high}"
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

command -v agy >/dev/null || { echo "ERROR: 'agy' not on PATH" >&2; exit 1; }
command -v jq  >/dev/null || { echo "ERROR: 'jq' not on PATH" >&2; exit 1; }

if [[ -f "$FIX/edit_description.txt" ]]; then
  echo "ERROR: $FIX is an editing fixture; this Partdown/PartUp harness currently supports generation fixtures only" >&2
  exit 1
fi

MODEL="${MODEL#agy/}"
MODEL_EFFORT=""
case "$MODEL" in
  *:*) MODEL_EFFORT="${MODEL##*:}"; MODEL="${MODEL%%:*}-$MODEL_EFFORT" ;;
  *-xhigh)  MODEL_EFFORT="xhigh" ;;
  *-low)    MODEL_EFFORT="low" ;;
  *-medium) MODEL_EFFORT="medium" ;;
  *-high)   MODEL_EFFORT="high" ;;
  *-max)    MODEL_EFFORT="max" ;;
esac
EFFORT_ARGS=()
[[ -n "$MODEL_EFFORT" ]] && EFFORT_ARGS=(--effort "$MODEL_EFFORT")

# Keep each conversation outside the repository so it cannot discover prior
# attempts for the same fixture. Mirror all artifacts back on exit (excluding
# the temporary copy of the Partdown language reference).
REAL_WORK="$WORK"
mkdir -p "$REAL_WORK"
REAL_WORK="$(cd "$REAL_WORK" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/cgb_pd_fixture.XXXXXX")"
cleanup() {
  rm -rf "$WORK/reference" 2>/dev/null || true
  cp -a "$WORK"/. "$REAL_WORK"/ 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

DRAWING_LIST=()
for img in "$FIX"/input*.png; do
  [[ -f "$img" ]] || continue
  cp "$img" "$WORK"/
  DRAWING_LIST+=("$(basename "$img")")
done
[[ ${#DRAWING_LIST[@]} -gt 0 ]] || { echo "ERROR: no input*.png found in $FIX" >&2; exit 1; }
[[ -f "$FIX/description.yaml" ]] && cp "$FIX/description.yaml" "$WORK"/

if [[ -d "$REPO_ROOT/reference" ]]; then
  cp -R "$REPO_ROOT/reference" "$WORK/reference"
fi

OUT="$WORK/output.step"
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

echo "fixture: $FIX  (generation)"
echo "work:    $WORK"
echo "model:   $MODEL    effort: ${MODEL_EFFORT:-model default}    driver: agy $(agy --version 2>/dev/null || echo unknown)"
echo "partup:  $("$PARTUP_BIN" --version 2>/dev/null || echo unknown) ($PARTUP_BIN)"
echo "drawings: $DRAWINGS_TEXT"
echo "mode:    read-only plan, then resumed accept-edits execution"

export PATH="$PARTUP_DIR:$PATH"
cd "$WORK"

PROMPT_TEXT="$(< prompt.txt)"

PLAN_INSTRUCTION="The only project workspace for this fixture is $WORK. First inspect all drawing image(s) ($DRAWINGS_TEXT) at high resolution using read_file, and read reference/CHEATSHEET.md (opening specific chapters under reference/partdown-2/ or reference/partdown-3/index.md only for constructs you plan to use). Produce a concise, concrete Partdown CAD plan: dimension table with arithmetic axis chains, overall body family, feature/construction order in Partdown 2 (or Partdown 3 only if a Partdown 3 feature like draft or two-distance chamfer is genuinely needed), validation/section-render checks via partup, and final STEP export path. If any fine callout needs zoomed sips crops or Python trigonometry verification, list the exact crop regions and equations to verify first at the start of the next turn. This is the read-only planning turn: do not write model.part, run builds, or export output.step yet. Do NOT call any MCP tools (including build123d), do NOT use Python CAD libraries, do NOT delegate to subagents, and do NOT use the browser or web. Return a final plan executable immediately in the next turn."

agy --print "$PLAN_INSTRUCTION

$PROMPT_TEXT" \
  --mode plan \
  --dangerously-skip-permissions \
  --sandbox \
  --add-dir "$WORK" \
  --add-dir "$PARTUP_DIR" \
  --model "$MODEL" \
  "${EFFORT_ARGS[@]}" \
  --output-format stream-json \
  --print-timeout 120m \
  > plan.stream.jsonl

CONVERSATION_ID="$(jq -r 'select(.event == "init") | .conversation_id' plan.stream.jsonl | head -n1)"
[[ -n "$CONVERSATION_ID" && "$CONVERSATION_ID" != "null" ]] || {
  echo "ERROR: Agy planning turn did not return a conversation id"
  cp plan.stream.jsonl stream.jsonl
  exit 1
}

cp plan.stream.jsonl stream.jsonl

EXECUTE_INSTRUCTION="Execute the plan now. Work autonomously in $WORK using ONLY Partdown source files (primary file: model.part) compiled with $PARTUP_BIN. If your plan flagged any fine drawing callouts needing zoom inspection or coordinate trigonometry checks, batch the sips crops (PIL is not installed) and python3 math checks first in 1–2 shell calls before writing model.part. Do NOT call any MCP tools (never build123d), do NOT write Python CAD scripts (no build123d/cadquery/OCP), do NOT delegate to subagents, and do NOT use the browser or web. Check exact syntax in reference/CHEATSHEET.md or reference/partdown-2/ whenever partup reports a syntax or modelling error. As soon as a clean primary body builds, run \`$PARTUP_BIN build model.part --json --force -o $OUT\` so a valid STEP is always banked on disk, then iterate to full geometric fidelity, visually inspecting \`$PARTUP_BIN render model.part --json --force -o preview.png\` (plus scratch section-cut / underside renders when the part has internal cavities or bottom features) and checking \`$PARTUP_BIN info model.part --json\` dimensions/volume/solids against your dimension table. Overwrite $OUT only with an improved solid that passes \`$PARTUP_BIN check model.part --json\` and \`$PARTUP_BIN build model.part --json --force -o $OUT\` with solids == 1 (unless the drawing genuinely specifies multiple disjoint bodies). Continue until a clean, accurate STEP exists at exactly $OUT."

agy --print "$EXECUTE_INSTRUCTION" \
  --conversation "$CONVERSATION_ID" \
  --mode accept-edits \
  --dangerously-skip-permissions \
  --sandbox \
  --add-dir "$WORK" \
  --add-dir "$PARTUP_DIR" \
  --model "$MODEL" \
  "${EFFORT_ARGS[@]}" \
  --output-format stream-json \
  --print-timeout 120m \
  > execute.stream.jsonl

cat execute.stream.jsonl >> stream.jsonl

# Audit that no MCP tool calls leaked into the session.
MCP_CALL_COUNT="$(jq -s '[.[] | select(.event == "step_update" and .step_update.step_type == "tool" and .step_update.state != "ACTIVE" and ((.step_update.tool_info.name // "") == "call_mcp_tool"))] | length' stream.jsonl 2>/dev/null || echo 0)"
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
