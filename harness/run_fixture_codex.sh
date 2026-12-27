#!/usr/bin/env bash
# Run one CADGenBench fixture (generation or editing) through OpenAI Codex CLI
# using Partdown + PartUp (zero MCP servers, --ignore-user-config, workspace-write).
#
# Usage:
#   harness/run_fixture_codex.sh <fixture_input_dir> <work_dir> [model] [partup_bin]
#
#   model: e.g. gpt-6.3-astra:high (optional :effort suffix -> model_reasoning_effort)
set -euo pipefail

FIX="${1:?fixture input dir}"
WORK="${2:?work dir}"
MODEL="${3:-gpt-6.3-astra:high}"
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

CODEX_BIN="$(command -v codex 2>/dev/null || true)"
[[ -n "$CODEX_BIN" && -x "$CODEX_BIN" ]] || {
  echo "ERROR: 'codex' CLI not found on PATH" >&2
  exit 1
}

MODEL_EFFORT=""
case "$MODEL" in
  *:*) MODEL_EFFORT="${MODEL##*:}"; MODEL="${MODEL%%:*}" ;;
esac
EFFORT_ARGS=()
[[ -n "$MODEL_EFFORT" ]] && EFFORT_ARGS=(-c "model_reasoning_effort=\"$MODEL_EFFORT\"")

# Isolated temporary workspace outside the repository so concurrent workers
# cannot discover prior attempts. Mirror all artifacts back on exit.
REAL_WORK="$WORK"
mkdir -p "$REAL_WORK"
REAL_WORK="$(cd "$REAL_WORK" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/cgb_pd_codex.XXXXXX")"
cleanup() {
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
IMAGE_ARGS=()

if [[ -f "$FIX/edit_description.txt" ]]; then
  TASK="editing"
  cp "$FIX/edit_description.txt" "$WORK"/
  [[ -f "$FIX/input.step" ]] || { echo "ERROR: no input.step found in $FIX" >&2; exit 1; }
  cp "$FIX/input.step" "$WORK"/
  [[ -f "$FIX/input.mesh.npz" ]] && cp "$FIX/input.mesh.npz" "$WORK"/
  if [[ -d "$FIX/renders" ]]; then
    cp -R "$FIX/renders" "$WORK"/
    for img in "$WORK/renders"/iso.png "$WORK/renders"/front.png "$WORK/renders"/top.png "$WORK/renders"/right.png; do
      [[ -f "$img" ]] && IMAGE_ARGS+=(-i "$img")
    done
  fi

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
    IMAGE_ARGS+=(-i "$WORK/$(basename "$img")")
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
echo "model:   $MODEL    effort: ${MODEL_EFFORT:-model default}    driver: codex $("$CODEX_BIN" --version 2>/dev/null | head -n1 || echo unknown)"
echo "partup:  $("$PARTUP_BIN" --version 2>/dev/null || echo unknown) ($PARTUP_BIN)"
echo "inputs:  $INPUT_SUMMARY"
echo "mode:    single-turn-codex-exec (strict --ignore-user-config zero-MCP Partdown/PartUp isolation)"

export PATH="$PARTUP_DIR:$PATH"
cd "$WORK"

TOOL_NOTE="Workspace: $WORK. The input drawing/render PNGs are attached and also on disk in this workspace. Use your shell/file tools to inspect reference/*.md, author model.part, run $PARTUP_BIN, and inspect any rendered PNGs you create (with view_image if available). Follow every rule below strictly."
BASE_PROMPT="$TOOL_NOTE

$(< prompt.txt)"

set +e
printf '%s\n' "$BASE_PROMPT" | "$CODEX_BIN" exec \
  --ignore-user-config \
  --ignore-rules \
  --ephemeral \
  --skip-git-repo-check \
  -m "$MODEL" \
  "${EFFORT_ARGS[@]}" \
  -s workspace-write \
  -C "$WORK" \
  --add-dir "$PARTUP_DIR" \
  "${IMAGE_ARGS[@]}" \
  --json \
  - > "$WORK/stream.jsonl" 2> "$WORK/codex.stderr"
RC=$?
set -e

echo "codex_exit: $RC"
[[ -s "$WORK/codex.stderr" ]] && tail -n 15 "$WORK/codex.stderr"
exit "$RC"
