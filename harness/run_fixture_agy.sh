#!/usr/bin/env bash
# Run one CADGenBench fixture (generation or editing) through Google Antigravity
# CLI (agy) using Partdown + PartUp (no build123d MCP, no gateway).
#
# Each fixture uses two headless turns in one conversation:
#   1. read-only Plan mode inspects the drawing(s) or starting STEP renders +
#      edit request and commits to a concrete Partdown plan;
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
  rm -rf "$WORK/reference" "$WORK/_scratch" 2>/dev/null || true
  cp -a "$WORK"/. "$REAL_WORK"/ 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

[[ -f "$FIX/description.yaml" ]] && cp "$FIX/description.yaml" "$WORK"/
if [[ -d "$REPO_ROOT/reference" ]]; then
  cp -R "$REPO_ROOT/reference" "$WORK/reference"
fi

OUT="$WORK/output.step"

if [[ -f "$FIX/edit_description.txt" ]]; then
  TASK="editing"
  cp "$FIX/edit_description.txt" "$WORK"/
  [[ -f "$FIX/input.step" ]] || { echo "ERROR: no input.step found in $FIX" >&2; exit 1; }
  cp "$FIX/input.step" "$WORK"/
  [[ -f "$FIX/input.mesh.npz" ]] && cp "$FIX/input.mesh.npz" "$WORK"/
  [[ -d "$FIX/renders" ]] && cp -R "$FIX/renders" "$WORK"/

  python3 "$HERE/readings.py" prompt "$HERE/prompt_editing.txt" "$FIX/edit_description.txt" "$OUT" "$PARTUP_BIN" > "$WORK/prompt.txt"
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

echo "fixture: $FIX  ($TASK)"
echo "work:    $WORK"
echo "model:   $MODEL    effort: ${MODEL_EFFORT:-model default}    driver: agy $(agy --version 2>/dev/null || echo unknown)"
echo "partup:  $("$PARTUP_BIN" --version 2>/dev/null || echo unknown) ($PARTUP_BIN)"
echo "inputs:  $INPUT_SUMMARY"
echo "mode:    read-only plan, then resumed accept-edits execution"

export PATH="$PARTUP_DIR:$PATH"
cd "$WORK"

PROMPT_TEXT="$(< prompt.txt)"

if [[ "$TASK" == "editing" ]]; then
  if [[ -n "${CGB_ALTERNATE_READING:-}" ]]; then
    READING_PLAN_NOTE="plan how to verify and build the assigned reading in the prompt (or recognise if it contradicts the request's words or cannot be built on input.step)"
    READING_EXEC_NOTE="Before editing, verify the assigned reading against your measurements of input.step: if it contradicts the request's words or cannot be built on this part, write the reason in alternate_rejected.txt and stop (do not write readings.json). Otherwise"
  else
    READING_PLAN_NOTE="identify the one or two fair readings of the request to record in readings.json"
    READING_EXEC_NOTE="Right after measuring input.step and before editing anything, write readings.json in $WORK (listing the one or two fair readings and setting \"built\": 1 as specified in the prompt), then"
  fi
  PLAN_INSTRUCTION="The only project workspace for this fixture is $WORK. First inspect edit_description.txt and all reference renders under renders/ (iso.png, front.png, top.png, right.png) at high resolution using read_file, plus reference/CHEATSHEET.md and reference/partdown-2/imports.md. Do NOT read input.step raw as text — plan to measure its exact analytic planes, cylinders, cones, and tori using \`$PARTUP_BIN info input.step --json\` and \`$PARTUP_BIN inspect input.step --json\` at the start of the next turn. Produce a concise, concrete Partdown editing plan: identify the target feature(s) visible in renders/, exact inspect queries to run on input.step, $READING_PLAN_NOTE, how to bank the unchanged baseline via stock = import(\"input.step\") and partup build, the additive/subtractive Partdown operations needed to achieve the requested change without disturbing unrelated geometry, and the \`partup diff\` + multi-view/clipped render checks before final export. This is the read-only planning turn: do not write files, run builds, or export output.step yet. Do NOT call any MCP tools (including build123d), do NOT use Python CAD libraries, do NOT delegate to subagents, and do NOT use the browser or web. Return a final plan executable immediately in the next turn."
  EXECUTE_INSTRUCTION="Execute the plan now. Work autonomously in $WORK authoring Partdown source files (primary file: model.part, starting from stock = import(\"input.step\")) compiled and inspected with $PARTUP_BIN. First run \`$PARTUP_BIN info input.step --json\` and \`$PARTUP_BIN inspect input.step --json --planes --cylinders --cones --tori\` directly on input.step to extract exact target coordinates. $READING_EXEC_NOTE bank the unchanged baseline to $OUT via \`$PARTUP_BIN build model.part --json --force -o $OUT\`. Put temporary diagnostic renders/candidates under _scratch/. After editing model.part, build and render in one pass (\`$PARTUP_BIN build model.part --json --force -o _scratch/candidate.step --render _scratch/after_sheet.png --view sheet\`), prove the exact localized delta via \`$PARTUP_BIN diff input.step _scratch/candidate.step --json\`, visually inspect _scratch/after_sheet.png (plus any --view bottom or --clip section render needed), and promote to $OUT ONLY when verified. Never copy input.step directly to $OUT, never call any MCP tools (never build123d), never use Python CAD libraries (no build123d/cadquery/OCP), never delegate to subagents, and never use the browser or web."
else
  PLAN_INSTRUCTION="The only project workspace for this fixture is $WORK. First inspect all drawing image(s) ($DRAWINGS_TEXT) at high resolution using read_file, and read reference/CHEATSHEET.md (opening specific chapters under reference/partdown-2/ or reference/partdown-3/index.md only for constructs you plan to use). Produce a concise, concrete Partdown CAD plan: dimension table with arithmetic axis chains, overall body family, feature/construction order in Partdown 2 (or Partdown 3 only if a Partdown 3 feature like draft or two-distance chamfer is genuinely needed), validation/section-render/slice checks via partup, and final STEP export path. If any fine callout needs zoomed sips crops or Python trigonometry verification, list the exact crop regions and equations to verify first at the start of the next turn. This is the read-only planning turn: do not write model.part, run builds, or export output.step yet. Do NOT call any MCP tools (including build123d), do NOT use Python CAD libraries, do NOT delegate to subagents, and do NOT use the browser or web. Return a final plan executable immediately in the next turn."
  EXECUTE_INSTRUCTION="Execute the plan now. Work autonomously in $WORK using ONLY Partdown source files (primary file: model.part) compiled with $PARTUP_BIN. If your plan flagged any fine drawing callouts needing zoom inspection or coordinate trigonometry checks, batch the sips crops (PIL is not installed) and python3 math checks first in 1–2 shell calls before writing model.part. Do NOT call any MCP tools (never build123d), do NOT write Python CAD scripts (no build123d/cadquery/OCP), do NOT delegate to subagents, and do NOT use the browser or web. Check exact syntax in reference/CHEATSHEET.md or reference/partdown-2/ whenever partup reports a syntax or modelling error (read line/column in --json). As soon as a clean primary body builds, bank it and render a 2x2 sheet in one pass (\`$PARTUP_BIN build model.part --json --force -o $OUT --render preview_sheet.png --view sheet\`), then iterate to full geometric fidelity using \`$PARTUP_BIN render --view ... --clip ...\`, \`$PARTUP_BIN info --slices z --json\`, and \`$PARTUP_BIN inspect --cylinders --planes --json\`. Overwrite $OUT only with an improved solid that passes \`$PARTUP_BIN build\` with solids == 1 (unless the drawing genuinely specifies multiple disjoint bodies). Continue until a clean, accurate STEP exists at exactly $OUT."
fi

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
