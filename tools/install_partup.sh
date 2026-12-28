#!/usr/bin/env bash
# Install a pinned revision of pzfreo/partup into .partup/bin/partup and record
# its exact provenance (version, git commit, binary SHA-256) in
# .partup/partup_meta.json.
#
# Optionally pass --sync-ref to also fetch the matching Partdown language
# reference Markdown chapters into reference/ for local agent lookup.
#
# Usage:
#   tools/install_partup.sh [--rev <git-sha-or-tag>] [--sync-ref]
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
PARTUP_REPO="${PARTUP_REPO:-https://github.com/pzfreo/partup.git}"
PARTUP_REV="${PARTUP_REV:-a873233ec7d5b529b153cac79fb6e31cf990b086}"
SYNC_REF=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rev)
      PARTUP_REV="${2:?missing rev}"
      shift 2
      ;;
    --sync-ref)
      SYNC_REF=1
      shift
      ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

command -v cargo >/dev/null || { echo "ERROR: 'cargo' not on PATH" >&2; exit 1; }
command -v git   >/dev/null || { echo "ERROR: 'git' not on PATH" >&2; exit 1; }

PREFIX="$HERE/.partup"
mkdir -p "$PREFIX"

echo "Installing partup from $PARTUP_REPO @ $PARTUP_REV into $PREFIX ..."
cargo install --locked --force \
  --git "$PARTUP_REPO" \
  --rev "$PARTUP_REV" \
  --root "$PREFIX" \
  partup

BIN="$PREFIX/bin/partup"
[[ -x "$BIN" ]] || { echo "ERROR: expected binary at $BIN" >&2; exit 1; }

VERSION="$("$BIN" --version | awk '{print $NF}')"
SHA256="$(shasum -a 256 "$BIN" | awk '{print $1}')"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

cat > "$PREFIX/partup_meta.json" <<JSON
{
  "partup_version": "$VERSION",
  "partup_repo": "$PARTUP_REPO",
  "partup_git_commit": "$PARTUP_REV",
  "binary_path": "$BIN",
  "binary_sha256": "$SHA256",
  "installed_at_utc": "$TS"
}
JSON

echo "Installed: partup $VERSION ($PARTUP_REV)"
echo "Binary:    $BIN"
echo "SHA-256:   $SHA256"

if [[ "$SYNC_REF" -eq 1 ]]; then
  TMP_CLONE="$(mktemp -d "${TMPDIR:-/tmp}/partup_ref.XXXXXX")"
  trap 'rm -rf "$TMP_CLONE"' EXIT
  echo "Syncing Partdown reference docs from $PARTUP_REPO @ $PARTUP_REV ..."
  git init -q "$TMP_CLONE"
  git -C "$TMP_CLONE" remote add origin "$PARTUP_REPO"
  git -C "$TMP_CLONE" fetch -q --depth 1 origin "$PARTUP_REV"
  git -C "$TMP_CLONE" checkout -q FETCH_HEAD

  REF_DIR="$HERE/reference"
  rm -rf "$REF_DIR/partdown-2" "$REF_DIR/partdown-3"
  mkdir -p "$REF_DIR/partdown-2" "$REF_DIR/partdown-3"

  for f in "$TMP_CLONE"/docs/guide/partdown-2/reference/*.md; do
    cp "$f" "$REF_DIR/partdown-2/"
  done
  if [[ -f "$TMP_CLONE/docs/guide/partdown-2/export.md" ]]; then
    cp "$TMP_CLONE/docs/guide/partdown-2/export.md" "$REF_DIR/partdown-2/export.md"
  fi
  if [[ -f "$TMP_CLONE/docs/guide/partdown-3/index.md" ]]; then
    cp "$TMP_CLONE/docs/guide/partdown-3/index.md" "$REF_DIR/partdown-3/index.md"
  fi

  cat > "$REF_DIR/PROVENANCE.json" <<JSON
{
  "source_repo": "$PARTUP_REPO",
  "source_commit": "$PARTUP_REV",
  "partup_version": "$VERSION",
  "synced_at_utc": "$TS"
}
JSON
  echo "Synced reference docs -> $REF_DIR"
fi
