"""Validate and package a cgb-pd (Partdown + PartUp) CADGenBench submission.

Walks ``results/<run>/<id>/output.step``, runs the local validity gate
(preferring ``cadgenbench.common.validity.validate_step`` — the exact BRepCheck +
B-rep ``_is_watertight`` + welded manifold mesh + 1M-triangle + 50 MB ceiling
gate used on the Hugging Face Space — falling back to ``build123d-mcp`` only if
``cadgenbench`` is absent, invoked strictly post-hoc here), writes
``results/<run>/manifest.json``, and optionally builds the upload-ready ZIP.

IMPORTANT: the local gate is a close macOS prediction, not the authoritative
Linux server gate on CADGenBench's Hugging Face Space.

Usage:
  uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" \\
      --with build123d-mcp==0.3.90 --with trimesh --with scipy \\
      python package_submission.py results/<run> [--zip] [--full-set splits/all.txt]
"""

import argparse
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

CANDIDATE_NAMES = ("output.step", "output.stp")
MAX_STEP_FILE_BYTES = 50_000_000
REPO_URL = "https://github.com/pzfreo/cgb-pd"


def _model_slug(model: str, effort: str | None) -> str:
    """Normalize a model ID for a compact leaderboard identity."""
    slug = str(model).strip().lower()
    for prefix in ("agy/", "google/", "anthropic/"):
        if slug.startswith(prefix):
            slug = slug[len(prefix) :]
    if slug.startswith("claude-"):
        slug = slug[len("claude-") :]
    slug = re.sub(r"[^a-z0-9.]+", "-", slug).strip("-")

    if effort and effort not in {"model-default", "config-default"} and slug.endswith(f"-{effort}"):
        slug = slug[: -(len(effort) + 1)]

    match = re.fullmatch(r"(fable|opus|sonnet|haiku)-(\d+)-(\d+)", slug)
    if match:
        slug = f"{match.group(1)}-{match.group(2)}.{match.group(3)}"
    return slug


def derive_submission_name(manifest: dict) -> str:
    """Derive a truthful leaderboard name from immutable sweep provenance."""
    rm = manifest.get("run_meta")
    if not isinstance(rm, dict):
        raise ValueError("cannot package ZIP without results/<run>/run_meta.json")

    model = rm.get("model")
    if not model or model == "unknown":
        raise ValueError("cannot package ZIP: run_meta.json has no resolved model")
    effort = rm.get("reasoning_effort")
    model_slug = _model_slug(model, effort)
    if not model_slug:
        raise ValueError("cannot package ZIP: model does not produce a valid name slug")

    partup_version = rm.get("partup_version")
    if not partup_version or partup_version == "unknown":
        raise ValueError("cannot package ZIP: run_meta.json has no resolved partup_version")

    parts = ["partup", str(partup_version), model_slug]
    if effort and effort not in {"model-default", "config-default"}:
        parts.append(re.sub(r"[^a-z0-9.]+", "-", str(effort).lower()).strip("-"))
    return "-".join(parts)


def resolve_submission_name(manifest: dict, requested_name: str | None = None) -> str:
    """Return the automatic name, rejecting manual names that obscure identity."""
    derived = derive_submission_name(manifest)
    if not requested_name:
        return derived
    if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", requested_name):
        raise ValueError(
            "invalid --name: use lowercase letters, digits, single hyphens, and dots only"
        )
    if requested_name != derived and not requested_name.startswith(f"{derived}-"):
        raise ValueError(
            f"invalid --name {requested_name!r}; it must be {derived!r} or begin "
            f"with {derived + '-'!r}"
        )
    return requested_name


def _detect_gate_engine(preferred: str = "auto") -> str:
    if preferred in {"cadgenbench", "build123d-mcp"}:
        return preferred
    try:
        import cadgenbench.common.validity  # noqa: F401
        return "cadgenbench"
    except ImportError:
        return "build123d-mcp"


def proxy_gate(step_path: Path, engine: str = "auto") -> dict:
    """Run the local STEP validity gate (preferring cadgenbench.validate_step)."""
    size = step_path.stat().st_size
    if size == 0:
        return {
            "passes_gate": False,
            "reasons": ["STEP file is empty (0 bytes)"],
            "mesh_check": "skipped",
            "gate_engine": engine,
            "warnings": [],
        }
    if size > MAX_STEP_FILE_BYTES:
        return {
            "passes_gate": False,
            "reasons": [
                f"STEP file is {size} bytes, over CADGenBench's "
                f"{MAX_STEP_FILE_BYTES}-byte ceiling; the grader rejects it unread"
            ],
            "mesh_check": "skipped",
            "gate_engine": engine,
            "warnings": [],
        }

    resolved = _detect_gate_engine(engine)
    if resolved == "cadgenbench":
        from cadgenbench.common.validity import validate_step

        res = validate_step(step_path)
        return {
            "passes_gate": bool(res.is_valid),
            "brep_valid": bool(res.is_watertight),
            "reasons": list(res.topology_errors),
            "mesh_check": "cadgenbench-validate_step",
            "gate_engine": "cadgenbench",
            "warnings": [],
        }

    from build123d import Compound, import_step
    from build123d_mcp.tools.validate import _gate_report, _run_mesh_gate_subprocess

    shp = import_step(str(step_path))
    solids = shp.solids()
    if not solids:
        shape = shp
    elif len(solids) == 1:
        shape = solids[0]
    else:
        shape = Compound(children=list(solids))

    mesh_override = _run_mesh_gate_subprocess(str(step_path), timeout=180)
    if mesh_override is None:
        return {
            "passes_gate": False,
            "reasons": [
                "mesh gate subprocess timed out (>180s) — likely degenerate or un-meshable face"
            ],
            "mesh_check": "timeout",
            "gate_engine": "build123d-mcp",
            "warnings": [],
        }
    rep = _gate_report(
        shape,
        exact=True,
        mesh_override=mesh_override,
    )
    rep["gate_engine"] = "build123d-mcp"
    return rep


def build_submission_zip(
    root: Path,
    manifest: dict,
    full_set_path: str,
    submitter: str,
    name: str | None = None,
) -> Path:
    """Build upload-ready zip: meta.json + every canonical fixture dir at root."""
    name = resolve_submission_name(manifest, name)
    rm = manifest.get("run_meta", {})
    model = rm.get("model", "unknown")
    effort = rm.get("reasoning_effort")
    model_desc = (
        f"{model} (reasoning effort: {effort})"
        if effort and effort not in {"model-default", "config-default"}
        else model
    )
    agent_driver = rm.get("agent_driver", "antigravity-cli")
    driver_version = rm.get("driver_cli_version") or rm.get("agy_cli_version", "unknown")
    if agent_driver == "claude-code":
        driver_label = f"Claude Code {driver_version}"
    elif agent_driver == "codex-cli":
        driver_label = f"OpenAI Codex CLI {driver_version}"
    else:
        driver_label = f"Google Antigravity CLI {driver_version}"
    agent_mode = rm.get("agent_mode", "plan-then-accept-edits")
    partup_version = rm.get("partup_version", "unknown")
    partup_commit = rm.get("partup_git_commit", "unknown")
    partup_rev = (
        f" @ {partup_commit[:12]}"
        if partup_commit and partup_commit not in {"unknown", "not-applicable"}
        else ""
    )
    commit = rm.get("git_commit", "unknown")
    task_family = rm.get("task_family", "generation")

    ids = []
    for line in Path(full_set_path).read_text().splitlines():
        tok = line.split("#", 1)[0].strip()
        if tok.isdigit():
            ids.append(tok)
    if not ids:
        sys.exit(f"no fixture ids in {full_set_path}")

    n_out = sum(
        1
        for fid in ids
        if (root / fid / "output.step").exists()
        and (root / fid / "output.step").stat().st_size > 0
    )
    agent_url = (
        f"{REPO_URL}/tree/{commit}"
        if commit and commit != "unknown"
        else REPO_URL
    )
    br_meta = rm.get("blind_review")
    br_note = ""
    if isinstance(br_meta, dict):
        ca = br_meta.get("candidate_run_a") or {}
        cb = br_meta.get("candidate_run_b") or {}
        decs = br_meta.get("decisions") or {}
        n_fix = sum(1 for v in decs.values() if v.get("decision") == "FIX")
        br_note = (
            f" 2-agent blind review ({ca.get('model')}:{ca.get('effort')} + "
            f"{cb.get('model')}:{cb.get('effort')}; reviewer {br_meta.get('reviewer_model')}, "
            f"{n_fix} FIX)."
        )

    pose_meta = rm.get("pose_canonicalization")
    pose_note = ""
    if isinstance(pose_meta, dict):
        pmode = pose_meta.get("mode", "bbox-xyz")
        pgen = pose_meta.get("generation_transformed", 0)
        pose_note = (
            f" Post-run rigid pose ({pmode}, det=+1, pure STEP) on {pgen} gen."
        )

    notes = (
        f"Model {model_desc} via {driver_label} ({agent_mode}) "
        f"+ Partdown / PartUp {partup_version}{partup_rev} (no build123d MCP). "
        f"Harness: cgb-pd @ {commit[:12]}. "
        f"{n_out}/{len(ids)} ({task_family}).{br_note}{pose_note}"
    )[:500]

    meta = {
        "submitter_name": submitter,
        "submission_name": name,
        "agent_url": agent_url,
        "notes": notes,
        "agree_to_publish": True,
    }

    stage = Path("submit") / root.name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    (stage / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    for fid in ids:
        d = stage / fid
        d.mkdir()
        out = root / fid / "output.step"
        if out.exists() and out.stat().st_size > 0:
            shutil.copy(out, d / "output.step")

    zip_path = Path("submit") / f"{name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(stage / "meta.json", "meta.json")
        for fid in ids:
            zf.write(stage / fid, f"{fid}/")
            f = stage / fid / "output.step"
            if f.exists():
                zf.write(f, f"{fid}/output.step")

    print(f"\n=== submission zip: {zip_path} ===")
    print(f"  fixtures        : {len(ids)} dirs, {n_out} with output.step")
    print(f"  submitter_name  : {submitter}")
    print(f"  submission_name : {name}")
    print(f"  agent_url       : {agent_url}")
    print(f"  notes           : {notes}")
    return zip_path


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("results_dir", help="a results/<run> directory holding <id>/output.step subdirs")
    ap.add_argument(
        "--zip", action="store_true", help="build the upload-ready submission zip (auto meta.json)"
    )
    ap.add_argument(
        "--full-set",
        default="splits/all.txt",
        help="canonical full fixture-id list to pad the zip to (default: splits/all.txt)",
    )
    ap.add_argument("--submitter", default="pzfreo", help="meta.json submitter_name")
    ap.add_argument(
        "--name",
        default=None,
        help=(
            "optional suffix-bearing submission_name; by default derived from "
            "run_meta.json, and any override must retain the complete derived prefix"
        ),
    )
    ap.add_argument(
        "--skip-proxy-gate",
        action="store_true",
        help="skip the OCCT/mesh proxy gate (size/presence check only)",
    )
    ap.add_argument(
        "--gate-engine",
        choices=("auto", "cadgenbench", "build123d-mcp"),
        default="auto",
        help="local validity gate engine (default: auto, preferring cadgenbench.validate_step)",
    )
    args = ap.parse_args()

    root = Path(args.results_dir)
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")

    fixtures = sorted(
        (d for d in root.iterdir() if d.is_dir() and d.name.isdigit()),
        key=lambda d: int(d.name),
    )
    if not fixtures:
        sys.exit(f"no <id>/ subdirectories under {root}")

    manifest: dict = {"run": root.name, "fixtures": {}}
    meta_path = root / "run_meta.json"
    if meta_path.exists():
        try:
            manifest["run_meta"] = json.loads(meta_path.read_text())
        except (json.JSONDecodeError, OSError):
            pass

    from importlib.metadata import PackageNotFoundError, version as _pkg_version

    def _ver(pkg: str):
        try:
            return _pkg_version(pkg)
        except PackageNotFoundError:
            return None

    gate_engine = "skipped" if args.skip_proxy_gate else _detect_gate_engine(args.gate_engine)
    manifest["proxy_gate_versions"] = {
        "engine": gate_engine,
        "cadgenbench": _ver("cadgenbench"),
        "build123d_mcp": _ver("build123d-mcp"),
        "build123d": _ver("build123d"),
        "note": "post-hoc local proxy validity gate only; not used during generation",
    }

    n_present = n_valid = 0
    for d in fixtures:
        step = next((d / name for name in CANDIDATE_NAMES if (d / name).exists()), None)
        part_src = d / "model.part"
        entry: dict = {
            "present": step is not None,
            "file": step.name if step else None,
            "bytes": step.stat().st_size if step else 0,
            "has_model_part": part_src.exists(),
        }

        if step is None:
            entry["proxy_status"] = "missing"
        else:
            n_present += 1
            if args.skip_proxy_gate:
                entry["proxy_status"] = "skipped"
            else:
                try:
                    rep = proxy_gate(step, engine=gate_engine)
                    entry["proxy_status"] = "PASS" if rep["passes_gate"] else "FAIL"
                    entry["proxy_reasons"] = rep.get("reasons", [])
                    entry["proxy_mesh_check"] = rep.get("mesh_check")
                    entry["proxy_gate_engine"] = rep.get("gate_engine", gate_engine)
                    entry["proxy_warnings"] = rep.get("warnings", [])
                    if rep["passes_gate"]:
                        n_valid += 1
                except Exception as exc:  # noqa: BLE001
                    entry["proxy_status"] = "ERROR"
                    entry["error"] = str(exc)

        manifest["fixtures"][d.name] = entry

    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    n = len(fixtures)
    print(f"\n=== submission '{root.name}' ===")
    print(f"fixtures listed   : {n}")
    print(f"output present    : {n_present}/{n}  ({n - n_present} missing -> score 0)")
    if args.skip_proxy_gate:
        print("proxy gate        : skipped (--skip-proxy-gate)")
    else:
        print(f"proxy gate engine : {gate_engine}")
        print(f"proxy gate PASS   : {n_valid}/{n_present} present  (local macOS check; HF Linux gate is authoritative)")
        if n_valid < n_present:
            failed_ids = [fid for fid, e in manifest["fixtures"].items() if e.get("proxy_status") not in ("PASS", "skipped")]
            print(f"FAILED fixtures   : {', '.join(failed_ids)}")
    print(f"manifest          : {root / 'manifest.json'}")

    if args.zip:
        try:
            build_submission_zip(root, manifest, args.full_set, args.submitter, args.name)
        except ValueError as exc:
            sys.exit(f"cannot build submission ZIP: {exc}")

    print("\nnext steps:")
    print("  1. inspect results/<run>/manifest.json for any FAIL/missing fixtures")
    print("  2. upload submit/<submission_name>.zip at")
    print("     https://huggingface.co/spaces/HuggingAI4Engineering/CADGenBench")


if __name__ == "__main__":
    main()
