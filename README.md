# cgb-pd

A reproducible [CADGenBench](https://huggingface.co/spaces/HuggingAI4Engineering/CADGenBench) **generation** pipeline using **Google Antigravity CLI (`agy`) + Partdown + [PartUp](https://github.com/pzfreo/partup)** — no `build123d` MCP server, no gateway.

CADGenBench is tool-agnostic: a submission is one `output.step` per fixture, scored server-side behind a hard validity gate. This repository drives `agy` to author parametric **Partdown** (`model.part`), compiles it locally with a pinned **`partup`** binary into `output.step`, validates outputs locally with a proxy gate, and packages upload-ready submission zips with full provenance.

## What the system is (and what's measured)

The benchmark scores a complete system, not a bare model:

> `agy` (pinned model + effort + `plan-then-accept-edits` mode) + pinned `partup` binary + bundled Partdown reference (`reference/`) + generic prompt (`harness/prompt_generation.txt`).

All four are stamped into `results/<run_name>/run_meta.json` and carried into the packaged `meta.json` (`agent_url` points to the exact git commit of this repo).

## Honest-use rules

- **Generic prompt only**: `harness/prompt_generation.txt` is generic across all generation fixtures. Never encode fixture-specific hints or answers.
- **Disjoint dev/test splits**: tune prompts/harness only on `splits/dev.txt` (`102`); report numbers on `splits/test.txt` (48 generation fixtures, disjoint from `dev.txt`) or `splits/smoke3.txt` (`105`, `115`, `125`).
- **No CAD tool leakage**: `run_sweep.sh` temporarily disables any enabled `build123d` MCP server in `agy` for the duration of the sweep (restoring it on exit), passes `--disable-slash-commands` and `--sandbox`, and audits `stream.jsonl` for stray `call_mcp_tool` calls. All geometry must come from Partdown compiled by `partup`.
- **Commit before reportable sweeps**: `run_sweep.sh` records `git_commit` and `git_dirty` (plus `uncommitted.patch` if dirty). Commit cleanly before any run you plan to publish.

## Prerequisites

- `agy` (Google Antigravity CLI), `uv`, `jq`, `cargo`, and `python3` on `PATH`.
- Pinned `partup` binary installed via `tools/install_partup.sh`:

```sh
tools/install_partup.sh --sync-ref
```

This builds `pzfreo/partup` at the pinned commit into `.partup/bin/partup`, writes `.partup/partup_meta.json` (version, commit, SHA-256), and syncs the matching Partdown 2 & 3 Markdown reference chapters into `reference/`.

## Run a sweep

```sh
./run_sweep.sh <fixtures_file> <run_name> [model] [jobs] [partup_bin]
```

Examples:

```sh
# 3-fixture smoke test (disjoint from dev 102)
./run_sweep.sh splits/smoke3.txt smoke3-neon-high gemini-4-neon-high 3

# 3-fixture smoke test with Claude Code (Opus 5.6 medium, subscription + quota gate)
./run_sweep.sh splits/smoke3.txt smoke3-opus56-med claude-opus-5-6:medium 3

# Full 81-fixture sweep (49 generation + 32 editing)
./run_sweep.sh splits/all.txt full81-opus56-med claude-opus-5-6:medium 4
```

- `model` defaults to `gemini-4-neon-high` (`agy` driver; run `agy models` to see available model IDs; optional `agy/` prefix or `:effort` suffix is accepted and normalized). Models prefixed with `claude-` (e.g. `claude-opus-5-6:medium`) route automatically to Claude Code (`harness/run_fixture_claude.sh`) with strict zero-MCP / zero-plugin isolation (`--setting-sources "" --strict-mcp-config`), subscription auth by default (set `CGB_CLAUDE_USE_API_KEY=1` to bill `ANTHROPIC_API_KEY`), and automatic quota pause/resume (`harness/quota_gate_claude.sh`).
- `jobs` defaults to `4` (each fixture runs in an isolated temporary workspace outside this repo so concurrent workers cannot collide or discover prior attempts). By default `run_sweep.sh` schedules fixtures Longest-Processing-Time-First (heavy editing STEPs first, then generation; set `CGB_NO_LPT=1` to keep list order) and caches fetched public inputs under `.fixture_cache/` (gitignored) to avoid repeating `uv run` fetches across sweeps.
- `partup_bin` defaults to `.partup/bin/partup` (or `partup` on `PATH` if `.partup/bin/partup` is absent).
- For 2-agent blind review (`tools/blind_review.py`), pre-compute uses a persistent warm `partup session` per fixture (loading each STEP once for `info`/`audit`/multi-view renders/in-memory `diff`, including `input_audit` on editing fixtures), schedules fixtures LPT-first (`--no-lpt` to disable), and fast-picks clean geometrically identical (`diff_a_vs_b.unchanged == true`) pairs deterministically without spending an LLM review turn (`--no-unanimous-fast-path` to force LLM review on every fixture). For low-cost adaptive tie-breaking (~10–20% extra sweep tokens instead of a full 3rd sweep), run `--list-disagreements splits/disagree.txt` (0 LLM tokens), sweep only those material disagreements, and pass `--tiebreak-run results/<run_c>` for deterministic 2-of-3 consensus fast-picks.

### Two readings of an edit

Some edit requests can fairly be read two ways, and two sweeps often build the same one, which leaves the reviewer nothing to choose. So every editing run writes `readings.json` before it edits: the fair readings (one or two) and which it built. A sparse extra sweep then builds the other:

```sh
./run_sweep.sh splits/all.txt full-a gpt-6.3-sol:high 4
./run_sweep.sh splits/all.txt full-b claude-opus-5-6:high 4
CGB_ALTERNATE_OF=full-a,full-b ./run_sweep.sh splits/all.txt full-alt gpt-6.3-sol:high 4
python3 tools/blind_review.py splits/all.txt results/full-a results/full-b full-reviewed \
    --alternate-run results/full-alt
```

- `CGB_ALTERNATE_OF=full-a,full-b` runs only the edits where `full-a` and `full-b` agreed and either run listed a second reading (skipping edits where `full-a` and `full-b` already diverged; single-run `CGB_ALTERNATE_OF=full-a` also works), and records `alternate_of` in `run_meta.json` (even when 0 edits need an alternate). If that reading turns out to contradict the request, or can't be built, the run writes `alternate_rejected.txt` and there is no third candidate.
- `--alternate-run` can be passed alongside `--tiebreak-run` on an 81-fixture review: agreed ambiguous edits rotate the second reading across slots A, B and C (with both readings shown in alphabetical order, and identical A and B not fast-picked unless C is identical too), while material disagreements and validity rescues use `--tiebreak-run`.
- Generation is unaffected. `CGB_ALTERNATE_OF` has not been scored yet.

Each fixture runs two headless `agy` turns in one conversation:
1. **`--mode plan`**: reads `input.png` (and `input2.png` when present) plus `reference/partdown-2/`, produces a dimension table with axis arithmetic chains and a Partdown construction plan.
2. **`--mode accept-edits`** (resuming the exact conversation): writes `model.part`, validates with `partup check --json` / `partup info --json`, visually inspects `partup render --json --force -o preview.png`, and builds `output.step` with `partup build --json --force`.

Outputs land at:
- `results/<run_name>/<id>/output.step` (plus `model.part` for inspection/reproducibility)
- `results/<run_name>/run_meta.json` (full sweep provenance)
- `logs/<run_name>/<id>.log` (filtered, publishable session log — **intentionally tracked in git**)
- `work/<run_name>/<id>_run/` (full raw `stream.jsonl`, previews, driver logs — gitignored)

Watch a live fixture run from another terminal:

```sh
tail -n0 -f work/<run_name>/<id>_run/stream.jsonl \
  | python3 harness/stream_filter_agy.py work/<run_name>/<id>_run
```

## Post-run generation pose canonicalization (optional)

CADGenBench's aligner (`cadgenbench.eval.alignment`) tests `identity = (I, 0)` alongside coarse PCA candidates using a least-rotation tie-breaker (`0.005 * diag` Chamfer tolerance). Controlled A/B testing showed that shifting parts already resting on `z = 0` down to `z_ctr = 0` hurts `(I, 0)` alignment, while laying clearly upright `XZ`-built parts (`dim_Y < 0.75 * min(dim_X, dim_Z)`) flat onto `XY` via `Rx(-90°)` recovers large alignment wins. Because `partup` itself should not arbitrarily relocate a user's coordinate frame, `cgb-pd` provides a strictly blind, deterministic, proper rigid-body (`det = +1`) post-run tool for **generation fixtures only** (editing fixtures `>= 200` and already-flat generation fixtures are copied byte-for-byte untouched):

```sh
python3 tools/canonicalize_pose.py results/<src_run> results/<dst_run> --mode lay-flat-z0
```

It transforms 3D `CARTESIAN_POINT` and `DIRECTION` entities directly in ISO-10303-21 STEP text (preserving native `springrep` STEP files without OCCT re-export), verifies exact volume, face/solid count, genus, and resulting bounding box via `.partup/bin/partup info`, and stamps `pose_canonicalization` provenance into `run_meta.json` and `canonicalize_meta.json`.

## Pre-sweep STEP round-trip gate (before bumping `partup`)

Whenever you upgrade the pinned `partup` binary, run the ~90-second zero-edit passthrough gate across all 32 editing fixtures (`stock = import("input.step")`) before launching a full sweep to catch any B-rep, mesh-open-edge, or volume-drift regression upfront:

```sh
uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" \
  --with build123d-mcp==0.3.90 --with trimesh --with scipy \
  --with huggingface_hub python tools/preflight_roundtrip.py --jobs 4
```

## Validate & package a submission

Run `package_submission.py` after a sweep. It checks every `output.step` locally using `cadgenbench.common.validity.validate_step` (exact BRepCheck + B-rep `_is_watertight` + welded manifold mesh + 1M-triangle + 50 MB ceiling gate; falls back to `build123d-mcp` if `cadgenbench` is omitted — invoked strictly post-hoc, never during generation) and writes `results/<run_name>/manifest.json`:

```sh
uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" \
  --with build123d-mcp==0.3.90 --with trimesh --with scipy \
  python package_submission.py results/<run_name>
```

To build the upload-ready ZIP (padded to all 81 canonical directories in `splits/all.txt` with auto-stamped `meta.json`):

```sh
uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" \
  --with build123d-mcp==0.3.90 --with trimesh --with scipy \
  python package_submission.py results/<run_name> --zip
```

For a small smoke-test ZIP containing only a subset of fixture directories, pass `--full-set splits/smoke3.txt` (do **not** use a reduced `--full-set` for full leaderboard uploads). You can append a suffix to the derived name via `--name partup-<version>-<model>-<effort>-<suffix>`.

Upload the generated `submit/<submission_name>.zip` at:
https://huggingface.co/spaces/HuggingAI4Engineering/CADGenBench

> **Proxy vs. authoritative gate**: The local proxy gate predicts CADGenBench's Linux server gate closely, but the Hugging Face Space's own Linux gate is authoritative.

## Local scoring against near-GT references

For fast local iteration on the 23 generation fixtures where `CadExpert-Harness + PytR` scored `> 0.9899` (`splits/gt23.txt`, with a random 10-fixture subset in `splits/gt23-sample10.txt`), run:

```sh
uv run --python 3.12 --with build123d-mcp==0.3.90 --with trimesh --with scipy \
  python tools/score_local.py results/<run_name> --fetch-ref
```

Reference STEPs are cached strictly post-hoc under `.ref_gt/` (gitignored and never exposed to `agy`). Scoring uses rigid alignment only (no uniform scaling) and reports the proxy validity gate, surface F1 (@1% and @2% bbox diagonal), voxel Volume IoU, and normalized Chamfer.

## Check the leaderboard

```sh
python3 tools/fetch_leaderboard.py
python3 tools/fetch_leaderboard.py --format json
python3 tools/fetch_leaderboard.py --log
```

## Repository layout

```text
cgb-pd/
├── run_sweep.sh                 # parallel sweep driver + provenance stamper
├── package_submission.py        # local proxy validity gate + submission ZIP builder
├── harness/
│   ├── fetch_fixture.py         # pulls public inputs from HuggingAI4Engineering/cadgenbench-data
│   ├── run_fixture_agy.sh       # 2-turn Agy (plan -> accept-edits) Partdown/PartUp driver
│   ├── prompt_generation.txt    # generic drawing -> Partdown -> STEP prompt
│   └── stream_filter_agy.py     # converts stream.jsonl -> committable logs/<run>/<id>.log
├── reference/                   # pinned Partdown 2 & 3 Markdown reference from pzfreo/partup
├── splits/                      # all.txt, generation49.txt, dev.txt, test.txt, smoke3.txt
├── tools/
│   ├── install_partup.sh        # builds pinned partup into .partup/bin/partup + syncs reference/
│   ├── preflight_roundtrip.py   # pre-sweep zero-edit STEP round-trip regression gate (32 edit fixtures)
│   ├── blind_review.py          # blind 2-candidate reviewer & targeted fixer (claude / codex / agy)
│   ├── canonicalize_pose.py     # blind rigid-body (det=+1) pose canonicalizer for generation STEPs
│   ├── score_local.py           # post-hoc local scorer against near-GT references
│   └── fetch_leaderboard.py     # fetches & diffs CADGenBench leaderboard results.jsonl
├── logs/                        # committed filtered session logs for submission audit
└── work/, results/, submit/, .partup/  # gitignored runtime/build artifacts
```
