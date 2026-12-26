# AGENTS.md — cgb-pd

Project-specific rules for AI agents maintaining or running this repository.

**`README.md` is the source of truth** for the pipeline (installation, sweep arguments, packaging, submission layout). Keep changes consistent with it.

## Reproducibility & Provenance Rules
- Always run sweeps via `./run_sweep.sh`, never via ad-hoc loops over `harness/run_fixture_agy.sh` (which skip `run_meta.json`, MCP isolation, and `logs/` capture).
- Commit prompt, reference, or harness changes before any reportable sweep so `run_meta.json` records a clean `git_commit` (`git_dirty: false`).
- Never gitignore `logs/` — filtered per-fixture logs (`logs/<run>/<id>.log`) are verification evidence tied to the submission commit.
- Never encode fixture-specific hints, coordinates, or dimensions in `harness/prompt_generation.txt`.

## Tool Isolation
- During generation runs, the agent must ONLY author Partdown (`model.part`) and compile/inspect/render/export via the pinned `partup` binary.
- `run_sweep.sh` disables `agy`'s `build123d` MCP server (if enabled) before fan-out and restores it on exit. Do not rely on `build123d` MCP or Python CAD libraries inside fixture runs.
- `package_submission.py` uses `build123d-mcp`'s BRepCheck + mesh-manifold gate strictly post-hoc as a local proxy validity check before uploading to the HF Space (where CADGenBench's authoritative Linux gate runs).
