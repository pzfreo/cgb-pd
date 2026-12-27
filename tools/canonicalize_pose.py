#!/usr/bin/env python3
"""Post-run blind pose canonicalization for CADGenBench generation STEP outputs.

Applies a strictly blind, deterministic, proper rigid-body transform (det(R) = +1;
no scaling, no mirroring, no geometry edits) to generation fixtures only
(fixture ID < 200). Editing fixtures (>= 200) are copied byte-for-byte untouched
so they remain in the exact input.step coordinate frame.

Why this exists:
  CADGenBench's aligner (cadgenbench.eval.alignment._refine_alignment_candidates)
  evaluates unrefined PCA candidates alongside ICP-refined poses using a
  least-rotation tie-break (0.005 * diag Chamfer tolerance), and CADGenBench's
  own cheat sheet recommends:
    "Keep the bbox centered near the origin and orient the longest axis along X."

Implementation:
  Transforms ISO-10303-21 STEP 3D CARTESIAN_POINT and 3D DIRECTION entities in
  place while keeping 2D pcurve coordinates/directions invariant and keeping the
  root ADVANCED_BREP_SHAPE_REPRESENTATION placement at the world origin. This
  preserves native springrep STEP files verbatim (no OCCT re-export, no B-rep
  rewriting) and verifies exact volume, face count, solid count, genus, and
  resulting bounding box via the pinned `partup` binary.

Usage:
  python3 tools/canonicalize_pose.py results/<src_run> results/<dst_run> \\
      [--mode bbox-xyz|center-only] [--partup .partup/bin/partup]
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_RE_ENT = re.compile(r"^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;\s*$")
_RE_VEC3 = re.compile(
    r"^(#\d+\s*=\s*(?:CARTESIAN_POINT|DIRECTION)\s*\(\s*'[^']*'\s*,\s*\()"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*,"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*,"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*"
    r"(\)\s*\)\s*;\s*)$"
)
_RE_ABSR = re.compile(
    r"^#(\d+)\s*=\s*ADVANCED_BREP_SHAPE_REPRESENTATION\s*\(\s*'[^']*'\s*,\s*\(([^)]*)\)"
)
_RE_A2P3D = re.compile(
    r"^#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*'([^']*)'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)\s*;\s*$"
)


def _cube_rotations() -> list[list[list[int]]]:
    """Return all 24 proper cube rotation matrices (det = +1)."""
    rots = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((-1, 1), repeat=3):
            R = [[0, 0, 0], [0, 0, 0], [0, 0, 0]]
            for col, (row, s) in enumerate(zip(perm, signs)):
                R[row][col] = s
            det = (
                R[0][0] * (R[1][1] * R[2][2] - R[1][2] * R[2][1])
                - R[0][1] * (R[1][0] * R[2][2] - R[1][2] * R[2][0])
                + R[0][2] * (R[1][0] * R[2][1] - R[1][1] * R[2][0])
            )
            if det == 1:
                rots.append(R)
    return rots


_CUBE_ROTATIONS = _cube_rotations()


def _mat_vec(R: list[list[float]], v: list[float]) -> list[float]:
    return [
        R[0][0] * v[0] + R[0][1] * v[1] + R[0][2] * v[2],
        R[1][0] * v[0] + R[1][1] * v[1] + R[1][2] * v[2],
        R[2][0] * v[0] + R[2][1] * v[1] + R[2][2] * v[2],
    ]


def _rot_angle_deg(R: list[list[float]]) -> float:
    tr = R[0][0] + R[1][1] + R[2][2]
    c = max(-1.0, min(1.0, (tr - 1.0) / 2.0))
    return math.degrees(math.acos(c))


def choose_transform(
    bmin: list[float], bmax: list[float], mode: str
) -> tuple[list[list[float]], list[float]] | None:
    """Choose proper rigid transform (R, t) mapping x -> R @ x + t, or None to skip."""
    dims = [bmax[i] - bmin[i] for i in range(3)]
    ctr = [(bmin[i] + bmax[i]) / 2.0 for i in range(3)]

    if mode == "lay-flat-z0":
        # Only rotate clearly upright XZ-built parts (dim_Y < 0.75 * min(dim_X, dim_Z))
        # flat onto XY via Rx(-90 deg) and center them; leave parts already resting
        # flat on XY untouched so z_min = 0 parts keep identity (I, 0) alignment.
        if dims[1] >= 0.75 * min(dims[0], dims[2]):
            return None
        R = [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]]
        Rc = _mat_vec(R, ctr)
        t = [-Rc[0], -Rc[1], -Rc[2]]
        return R, t

    if mode == "center-only":
        R = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
        t = [-ctr[0], -ctr[1], -ctr[2]]
        return R, t

    if mode != "bbox-xyz":
        raise ValueError(f"Unsupported mode: {mode}")

    # Pick proper cube rotation (det = +1) making dim_X >= dim_Y >= dim_Z
    # (within 0.5 mm tie tolerance), breaking ties by minimum rotation angle
    # so parts already in X >= Y >= Z get R = I (zero unnecessary rotation).
    tol = 0.5
    candidates: list[tuple[float, float, list[list[int]]]] = []
    for R_int in _CUBE_ROTATIONS:
        nd = [
            abs(R_int[i][0]) * dims[0]
            + abs(R_int[i][1]) * dims[1]
            + abs(R_int[i][2]) * dims[2]
            for i in range(3)
        ]
        if nd[0] + tol >= nd[1] and nd[1] + tol >= nd[2]:
            ang = _rot_angle_deg([[float(x) for x in row] for row in R_int])
            # Prefer exact ordering (no slack needed), then smallest rotation angle
            slack = max(0.0, nd[1] - nd[0]) + max(0.0, nd[2] - nd[1])
            candidates.append((round(slack, 6), round(ang, 6), R_int))

    candidates.sort(key=lambda item: (item[0], item[1]))
    R = [[float(x) for x in row] for row in candidates[0][2]]
    Rc = _mat_vec(R, ctr)
    t = [-Rc[0], -Rc[1], -Rc[2]]
    return R, t


def _fmt_num(x: float) -> str:
    if abs(x) < 1e-13:
        return "0.0"
    s = f"{x:.15g}"
    if "." not in s and "e" not in s and "E" not in s:
        s += ".0"
    return s.replace("e", "E")


def transform_step_file(
    src: Path, dst: Path, R: list[list[float]], t: list[float]
) -> dict:
    """Apply proper rigid transform x -> R @ x + t to a STEP file in pure text."""
    lines = src.read_text(encoding="utf-8", errors="strict").splitlines()

    # Identify the root placement AXIS2_PLACEMENT_3D inside ADVANCED_BREP_SHAPE_REPRESENTATION
    # so it stays at the world origin (0,0,0), Z=(0,0,1), X=(1,0,0) even if its
    # point/direction entities are shared with geometry placements.
    max_id = 0
    absr_refs: set[int] = set()
    a2p_map: dict[int, tuple[str, int, int, int]] = {}
    for line in lines:
        m = _RE_ENT.match(line)
        if m:
            eid = int(m.group(1))
            if eid > max_id:
                max_id = eid
        m_absr = _RE_ABSR.match(line)
        if m_absr:
            for tok in m_absr.group(2).split(","):
                tok = tok.strip()
                if tok.startswith("#"):
                    absr_refs.add(int(tok[1:]))
        m_a2p = _RE_A2P3D.match(line)
        if m_a2p:
            a2p_map[int(m_a2p.group(1))] = (
                m_a2p.group(2),
                int(m_a2p.group(3)),
                int(m_a2p.group(4)),
                int(m_a2p.group(5)),
            )

    root_a2p_ids = [eid for eid in sorted(absr_refs) if eid in a2p_map]
    # Allocate 3 fresh origin entities at the end of DATA; for root AXIS2_PLACEMENT_3D(s)
    orig_pt_id = max_id + 1
    orig_z_id = max_id + 2
    orig_x_id = max_id + 3

    pts_transformed = 0
    dirs_transformed = 0
    out_lines: list[str] = []
    inserted_world_frame = False

    for line in lines:
        if line.strip() == "ENDSEC;" and root_a2p_ids and not inserted_world_frame and any(
            l.strip() == "DATA;" for l in out_lines
        ):
            out_lines.append(f"#{orig_pt_id}=CARTESIAN_POINT('',(0.0,0.0,0.0));")
            out_lines.append(f"#{orig_z_id}=DIRECTION('',(0.0,0.0,1.0));")
            out_lines.append(f"#{orig_x_id}=DIRECTION('',(1.0,0.0,0.0));")
            inserted_world_frame = True
            out_lines.append(line)
            continue

        m_a2p = _RE_A2P3D.match(line)
        if m_a2p and int(m_a2p.group(1)) in root_a2p_ids:
            eid = int(m_a2p.group(1))
            label = m_a2p.group(2)
            out_lines.append(
                f"#{eid}=AXIS2_PLACEMENT_3D('{label}',#{orig_pt_id},#{orig_z_id},#{orig_x_id});"
            )
            continue

        m_v3 = _RE_VEC3.match(line)
        if m_v3:
            prefix, sx, sy, sz, suffix = m_v3.groups()
            v = [float(sx), float(sy), float(sz)]
            rv = _mat_vec(R, v)
            if "CARTESIAN_POINT" in prefix:
                nv = [rv[0] + t[0], rv[1] + t[1], rv[2] + t[2]]
                pts_transformed += 1
            else:
                # Re-normalize direction for cleanliness
                nrm = math.sqrt(rv[0] * rv[0] + rv[1] * rv[1] + rv[2] * rv[2])
                nv = [rv[0] / nrm, rv[1] / nrm, rv[2] / nrm] if nrm > 0 else rv
                dirs_transformed += 1
            out_lines.append(
                f"{prefix}{_fmt_num(nv[0])},{_fmt_num(nv[1])},{_fmt_num(nv[2])}{suffix}"
            )
            continue

        out_lines.append(line)

    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return {
        "points_3d_transformed": pts_transformed,
        "directions_3d_transformed": dirs_transformed,
        "root_placements_pinned": root_a2p_ids,
    }


def partup_info(partup_bin: Path, step_path: Path) -> dict:
    out = subprocess.check_output(
        [str(partup_bin), "info", str(step_path), "--json"], text=True
    )
    return json.loads(out)


def is_generation_fixture(fid: str) -> bool:
    return fid.isdigit() and int(fid) < 200


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("src_run", type=Path, help="Source results/<run> directory")
    ap.add_argument("dst_run", type=Path, help="Destination results/<run> directory")
    ap.add_argument(
        "--mode",
        choices=("lay-flat-z0", "bbox-xyz", "center-only"),
        default="lay-flat-z0",
        help="Canonical pose rule for generation fixtures (default: lay-flat-z0)",
    )
    ap.add_argument(
        "--partup",
        type=Path,
        default=Path(".partup/bin/partup"),
        help="Path to pinned partup binary (default: .partup/bin/partup)",
    )
    ap.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite dst_run if it already exists",
    )
    args = ap.parse_args()

    if not args.src_run.is_dir():
        print(f"ERROR: source directory not found: {args.src_run}", file=sys.stderr)
        return 2
    if not args.partup.exists():
        print(f"ERROR: partup binary not found: {args.partup}", file=sys.stderr)
        return 2
    if args.dst_run.exists():
        if not args.overwrite:
            print(
                f"ERROR: destination already exists (use --overwrite): {args.dst_run}",
                file=sys.stderr,
            )
            return 2
        shutil.rmtree(args.dst_run)
    args.dst_run.mkdir(parents=True)

    fixture_dirs = sorted(
        [p for p in args.src_run.iterdir() if p.is_dir() and (p / "output.step").exists()],
        key=lambda p: p.name,
    )
    if not fixture_dirs:
        print(f"ERROR: no fixture output.step files found in {args.src_run}", file=sys.stderr)
        return 2

    records: dict[str, dict] = {}
    gen_transformed = 0
    edit_copied = 0

    for fdir in fixture_dirs:
        fid = fdir.name
        dst_fdir = args.dst_run / fid
        shutil.copytree(fdir, dst_fdir)

        if not is_generation_fixture(fid):
            edit_copied += 1
            records[fid] = {"action": "copied_unchanged", "reason": "editing_fixture"}
            continue

        src_step = fdir / "output.step"
        dst_step = dst_fdir / "output.step"
        before = partup_info(args.partup, src_step)
        chosen = choose_transform(before["bbox_min_mm"], before["bbox_max_mm"], args.mode)
        if chosen is None:
            records[fid] = {
                "action": "copied_unchanged",
                "reason": f"already_canonical_under_{args.mode}",
            }
            continue
        R, t = chosen
        stats = transform_step_file(src_step, dst_step, R, t)
        after = partup_info(args.partup, dst_step)

        # Strict invariance verification
        vol_b, vol_a = before["volume_mm3"], after["volume_mm3"]
        vol_rel = abs(vol_a - vol_b) / max(abs(vol_b), 1e-9)
        if vol_rel > 1e-6:
            raise RuntimeError(f"[{fid}] volume drift {vol_rel:.3e} ({vol_b} -> {vol_a})")
        if after["faces"] != before["faces"] or after["solids"] != before["solids"]:
            raise RuntimeError(
                f"[{fid}] topology count mismatch: faces {before['faces']}->{after['faces']} solids {before['solids']}->{after['solids']}"
            )
        gb = before.get("topology", {}).get("genus")
        ga = after.get("topology", {}).get("genus")
        if gb != ga:
            raise RuntimeError(f"[{fid}] genus mismatch: {gb} -> {ga}")

        new_ctr = [
            (after["bbox_min_mm"][i] + after["bbox_max_mm"][i]) / 2.0 for i in range(3)
        ]
        new_dims = [
            after["bbox_max_mm"][i] - after["bbox_min_mm"][i] for i in range(3)
        ]
        old_dims = [
            before["bbox_max_mm"][i] - before["bbox_min_mm"][i] for i in range(3)
        ]
        if max(abs(x) for x in new_ctr) > 1e-3:
            raise RuntimeError(f"[{fid}] post-transform bbox not centered: {new_ctr}")

        ang = _rot_angle_deg(R)
        gen_transformed += 1
        records[fid] = {
            "action": "canonicalized",
            "mode": args.mode,
            "rotation_deg": round(ang, 4),
            "R": R,
            "t_mm": [round(x, 6) for x in t],
            "dims_before_mm": [round(x, 3) for x in old_dims],
            "dims_after_mm": [round(x, 3) for x in new_dims],
            "bbox_center_after_mm": [round(x, 6) for x in new_ctr],
            "volume_rel_diff": vol_rel,
            **stats,
        }
        print(
            f"  [{fid}] OK  rot={ang:5.1f}deg  "
            f"dims={[round(x,1) for x in old_dims]}->{[round(x,1) for x in new_dims]}  "
            f"t={[round(x,1) for x in t]}"
        )

    # Carry forward & augment run_meta.json cleanly
    src_meta_path = args.src_run / "run_meta.json"
    if src_meta_path.exists():
        meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
    else:
        meta = {}
    meta["run"] = args.dst_run.name
    meta["pose_canonicalization"] = {
        "tool": "tools/canonicalize_pose.py",
        "mode": args.mode,
        "scope": "generation_only (fixture_id < 200); editing copied byte-for-byte",
        "transform_type": "proper_rigid_det_plus_1_pure_step",
        "source_run": args.src_run.name,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generation_transformed": gen_transformed,
        "editing_unchanged": edit_copied,
    }
    (args.dst_run / "run_meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    (args.dst_run / "canonicalize_meta.json").write_text(
        json.dumps(records, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"\nDone: {gen_transformed} generation STEPs canonicalized ({args.mode}), "
        f"{edit_copied} editing STEPs copied untouched -> {args.dst_run}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
