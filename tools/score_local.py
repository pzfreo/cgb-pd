#!/usr/bin/env python3
"""Local post-hoc scorer against high-confidence pseudo-GT STEPs (>0.9899).

Compares candidate ``results/<run>/<id>/output.step`` files against cached
reference STEPs from CadExpert-Harness + PytR
(``johnsmith_cadexpert-harness-pytr_20261126-115103.zip``) on fixtures where
that submission achieved CAD Score > 0.9899 (``splits/gt23.txt``).

Strictly post-hoc: never expose ``.ref_gt/`` to any agent sweep.
Rigid alignment ONLY (rotation + translation, NO uniform scaling — matching
CADGenBench's contract). Reports:
  - local OCCT/mesh proxy validity gate (PASS/FAIL)
  - bidirectional Surface Distance F1 at 1% and 2% of reference bbox diagonal
  - normalized Chamfer distance
  - volume ratio and voxel-estimated Volume IoU (aligned)
  - indicative shape score = 0.5 * F1(@1% diag) + 0.5 * VolIoU

Usage:
  uv run --python 3.12 --with build123d-mcp==0.3.90 --with trimesh --with scipy \\
      python tools/score_local.py results/<run> [--fetch-ref]
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

REF_ZIP_URL = (
    "https://huggingface.co/datasets/HuggingAI4Engineering/"
    "cadgenbench-submissions/resolve/main/submissions/"
    "johnsmith_cadexpert-harness-pytr_20261126-115103.zip"
)
DEFAULT_REF_DIR = Path(".ref_gt/cadexpert")
GT_REF_IDS = {
    # 23 generation fixtures (> 0.9899)
    "101", "105", "106", "109", "111", "114", "117", "119", "121", "122",
    "124", "128", "130", "132", "133", "135", "138", "140", "142", "145",
    "146", "147", "149",
    # 6 editing fixtures (> 0.9899)
    "205", "207", "218", "225", "231", "245",
}


def fetch_reference_steps(ref_dir: Path, fixture_ids: set[str] | None = None) -> None:
    """Download the reference zip and extract requested STEP files into ref_dir."""
    ref_dir.mkdir(parents=True, exist_ok=True)
    zip_cache = ref_dir / "source_submission.zip"
    if not zip_cache.exists():
        print(f"Downloading pseudo-GT submission ZIP to {zip_cache} ...")
        req = urllib.request.Request(
            REF_ZIP_URL, headers={"User-Agent": "cgb-pd-local-scorer/1"}
        )
        with urllib.request.urlopen(req, timeout=120) as resp, open(zip_cache, "wb") as fh:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
    want = fixture_ids or GT_REF_IDS
    extracted = 0
    with zipfile.ZipFile(zip_cache) as zf:
        for name in zf.namelist():
            parts = name.split("/")
            if len(parts) == 2 and parts[0] in want and parts[1] in ("output.step", "output.stp"):
                dest = ref_dir / parts[0] / "reference.step"
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(name))
                    extracted += 1
    print(f"Reference STEPs ready in {ref_dir} ({extracted} newly extracted)")


def load_solid(path: Path):
    from build123d import Compound, import_step

    shp = import_step(str(path))
    solids = shp.solids()
    if not solids:
        return shp
    if len(solids) == 1:
        return solids[0]
    return Compound(children=list(solids))


def proxy_validity(path: Path) -> dict:
    from build123d_mcp.tools.validate import _gate_report, _run_mesh_gate_subprocess

    if path.stat().st_size > 50_000_000:
        return {"passes_gate": False, "reasons": ["file > 50MB"]}
    shape = load_solid(path)
    mesh_override = _run_mesh_gate_subprocess(str(path), timeout=180)
    return _gate_report(
        shape,
        exact=True,
        mesh_override=mesh_override if mesh_override is not None else (0, 0, 0, 0, 0, False),
    )


def _cube_rotations():
    import numpy as np

    mats = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product([1, -1], repeat=3):
            M = np.zeros((3, 3))
            for i, p in enumerate(perm):
                M[i, p] = signs[i]
            if abs(np.linalg.det(M) - 1.0) < 1e-6:
                mats.append(M)
    return mats


def _principal_axes(pts):
    import numpy as np

    cov = np.cov(pts.T)
    vals, vecs = np.linalg.eigh(cov)
    order = np.argsort(vals)[::-1]
    V = vecs[:, order]
    if np.linalg.det(V) < 0:
        V[:, 2] *= -1
    return V


def _icp_rigid(src_pts, dst_tree, dst_pts, init_R, init_t, iters: int = 20):
    import numpy as np

    R = init_R.copy()
    t = init_t.copy()
    for _ in range(iters):
        cur = src_pts @ R.T + t
        dists, idx = dst_tree.query(cur)
        # Trim outliers above 90th percentile after initial coarse match
        cutoff = np.percentile(dists, 90)
        mask = dists <= max(cutoff, 1e-6)
        if mask.sum() < 10:
            break
        A = cur[mask]
        B = dst_pts[idx[mask]]
        mu_a = A.mean(axis=0)
        mu_b = B.mean(axis=0)
        H = (A - mu_a).T @ (B - mu_b)
        U, _, Vt = np.linalg.svd(H)
        dR = Vt.T @ U.T
        if np.linalg.det(dR) < 0:
            Vt[-1, :] *= -1
            dR = Vt.T @ U.T
        dt = mu_b - mu_a @ dR.T
        R = dR @ R
        t = t @ dR.T + dt
        if np.linalg.norm(dt) < 1e-4 and np.linalg.norm(dR - np.eye(3)) < 1e-4:
            break
    return R, t


def score_pair(out_path: Path, ref_path: Path) -> dict:
    import numpy as np
    import trimesh
    from scipy.spatial import cKDTree
    from trimesh.sample import sample_surface

    def to_mesh(p: Path):
        sol = load_solid(p)
        bb = sol.bounding_box()
        diag = float(np.linalg.norm([bb.size.X, bb.size.Y, bb.size.Z]))
        defl = max(diag / 1000.0, 0.05)
        v, f = sol.tessellate(defl)
        m = trimesh.Trimesh(
            vertices=np.array([(pt.X, pt.Y, pt.Z) for pt in v], dtype=np.float64),
            faces=np.array(f, dtype=np.int64),
            process=True,
        )
        return m, sol

    mo, sol_o = to_mesh(out_path)
    mg, sol_g = to_mesh(ref_path)

    gt_bb = mg.bounds[1] - mg.bounds[0]
    out_bb = mo.bounds[1] - mo.bounds[0]
    gd = float(np.linalg.norm(gt_bb))

    rng = np.random.default_rng(42)
    # Sample surface points reproducibly
    np.random.seed(42)
    gt_pts_full = np.asarray(sample_surface(mg, 40000)[0], dtype=np.float64)
    out_pts_full = np.asarray(sample_surface(mo, 40000)[0], dtype=np.float64)

    gt_center = mg.centroid if mg.is_volume else gt_pts_full.mean(axis=0)
    out_center = mo.centroid if mo.is_volume else out_pts_full.mean(axis=0)
    gt_c = gt_pts_full - gt_center
    out_c = out_pts_full - out_center

    # Coarse search on 5,000 points across 24 cube rotations + 4 PCA sign flips
    sub_idx_g = rng.choice(len(gt_c), size=min(5000, len(gt_c)), replace=False)
    sub_idx_o = rng.choice(len(out_c), size=min(5000, len(out_c)), replace=False)
    gt_sub = gt_c[sub_idx_g]
    out_sub = out_c[sub_idx_o]
    gt_sub_tree = cKDTree(gt_sub)

    cand_rotations = _cube_rotations()
    Vg = _principal_axes(gt_sub)
    Vo = _principal_axes(out_sub)
    for sx, sy in [(1, 1), (1, -1), (-1, 1), (-1, -1)]:
        S = np.diag([sx, sy, sx * sy])
        cand_rotations.append(Vg @ S @ Vo.T)

    # Also test bbox-center alignment alongside centroid alignment
    gt_bb_c = mg.bounds.mean(axis=0) - gt_center
    out_bb_c = mo.bounds.mean(axis=0) - out_center

    best_coarse = None
    for R in cand_rotations:
        for t0 in (np.zeros(3), gt_bb_c - out_bb_c @ R.T):
            op = out_sub @ R.T + t0
            d_og = gt_sub_tree.query(op)[0]
            score_c = float(d_og.mean())
            if best_coarse is None or score_c < best_coarse[0]:
                best_coarse = (score_c, R, t0)

    # Refine top candidates with rigid ICP (strictly rotation + translation, NO scaling)
    _, R_best, t_best = best_coarse
    R_ref, t_ref = _icp_rigid(out_sub, gt_sub_tree, gt_sub, R_best, t_best, iters=25)

    # Evaluate full 40k bidirectional surface distances at scale = 1.0
    aligned_out = out_c @ R_ref.T + t_ref
    d_og = cKDTree(gt_c).query(aligned_out)[0]
    d_go = cKDTree(aligned_out).query(gt_c)[0]

    def f1_at(tau: float) -> tuple[float, float, float]:
        prec = float((d_og < tau).mean())
        rec = float((d_go < tau).mean())
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        return f1, prec, rec

    f1_1pct, prec_1, rec_1 = f1_at(0.01 * gd)
    f1_2pct, prec_2, rec_2 = f1_at(0.02 * gd)
    chamfer = float(0.5 * (d_og.mean() + d_go.mean()))

    # Aligned volume IoU via uniform 3D grid sampling inside union bbox
    # Transform mo into gt_c coordinates (centroid-shifted)
    T = np.eye(4)
    T[:3, :3] = R_ref
    T[:3, 3] = t_ref - out_center @ R_ref.T
    mo_aligned = mo.copy()
    mo_aligned.apply_transform(T)
    mg_centered = mg.copy()
    mg_centered.apply_translation(-gt_center)

    vol_out = float(abs(sol_o.volume))
    vol_ref = float(abs(sol_g.volume))
    vol_ratio = (vol_out / vol_ref) if vol_ref > 0 else 0.0

    # Voxel IoU at ~96^3 grid over union bbox (finer pitch avoids thin-wall bias)
    lo = np.minimum(mo_aligned.bounds[0], mg_centered.bounds[0])
    hi = np.maximum(mo_aligned.bounds[1], mg_centered.bounds[1])
    span = hi - lo
    pitch = float(np.max(span) / 96.0)
    vol_iou = None
    try:
        vg = mg_centered.voxelized(pitch).fill()
        vo = mo_aligned.voxelized(pitch).fill()
        # Compare occupied voxel integer coordinates mapped to common origin `lo`
        def occ_keys(vox):
            pts = vox.points
            ijk = np.floor((pts - lo) / pitch + 0.5).astype(np.int64)
            return {tuple(row) for row in ijk}

        sg = occ_keys(vg)
        so = occ_keys(vo)
        union = len(sg | so)
        vol_iou = (len(sg & so) / union) if union > 0 else 0.0
    except Exception:
        vol_iou = None

    indicative_shape = (
        0.5 * f1_1pct + 0.5 * vol_iou if vol_iou is not None else f1_1pct
    )

    return {
        "gt_diag_mm": round(gd, 3),
        "gt_bbox_sorted_mm": [round(float(x), 2) for x in sorted(gt_bb)],
        "out_bbox_sorted_mm": [round(float(x), 2) for x in sorted(out_bb)],
        "f1_1pct_diag": round(f1_1pct, 4),
        "prec_1pct": round(prec_1, 4),
        "rec_1pct": round(rec_1, 4),
        "f1_2pct_diag": round(f1_2pct, 4),
        "norm_chamfer": round(chamfer / gd, 5) if gd > 0 else None,
        "vol_out_mm3": round(vol_out, 2),
        "vol_ref_mm3": round(vol_ref, 2),
        "vol_ratio": round(vol_ratio, 4),
        "vol_iou_voxel": round(vol_iou, 4) if vol_iou is not None else None,
        "indicative_shape": round(indicative_shape, 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("results_dir", help="results/<run> directory to score")
    ap.add_argument(
        "--ref-dir",
        default=str(DEFAULT_REF_DIR),
        help=f"directory holding cached pseudo-GT STEPs (default: {DEFAULT_REF_DIR})",
    )
    ap.add_argument(
        "--fetch-ref",
        action="store_true",
        help="download/extract missing pseudo-GT STEPs from CadExpert submission ZIP",
    )
    ap.add_argument(
        "--skip-gate",
        action="store_true",
        help="skip the OCCT/mesh validity gate (shape comparison only)",
    )
    args = ap.parse_args()

    root = Path(args.results_dir)
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")
    ref_dir = Path(args.ref_dir)

    fixtures = sorted(
        (d for d in root.iterdir() if d.is_dir() and d.name.isdigit()),
        key=lambda d: int(d.name),
    )
    if not fixtures:
        sys.exit(f"no <id>/ subdirectories under {root}")

    scoreable_ids = {d.name for d in fixtures if d.name in GT_REF_IDS}
    if args.fetch_ref or any(not (ref_dir / fid / "reference.step").exists() for fid in scoreable_ids):
        if scoreable_ids:
            fetch_reference_steps(ref_dir, scoreable_ids)

    report = {
        "run": root.name,
        "reference_source": "johnsmith_cadexpert-harness-pytr_20261126-115103 (fixtures >0.9899)",
        "fixtures": {},
    }

    print(f"\n=== Local Pseudo-GT Score: '{root.name}' (rigid align, NO rescaling) ===")
    print(f"{'ID':>4}  {'Gate':<4}  {'Edit':<6}  {'Shape':>6}  {'F1@1%':>6}  {'F1@2%':>6}  {'VolIoU':>6}  {'VolRat':>6}  {'Chamf':>7}  BBox (out vs ref)")
    print("-" * 108)

    shapes = []
    valid_cnt = 0
    scored_cnt = 0

    for d in fixtures:
        fid = d.name
        out_step = d / "output.step"
        ref_step = ref_dir / fid / "reference.step"
        entry: dict = {"present": out_step.exists(), "has_ref_gt": ref_step.exists()}

        if not out_step.exists():
            print(f"{fid:>4}  MISS  {'-':<6}  {'-':>6}  {'-':>6}  {'-':>6}  {'-':>6}  {'-':>6}  {'-':>7}  missing output.step")
            report["fixtures"][fid] = entry
            continue

        if args.skip_gate:
            gate_ok = True
            gate_str = "SKIP"
        else:
            rep = proxy_validity(out_step)
            gate_ok = bool(rep["passes_gate"])
            gate_str = "PASS" if gate_ok else "FAIL"
            entry["proxy_gate"] = gate_str
            entry["proxy_reasons"] = rep.get("reasons", [])
            if gate_ok:
                valid_cnt += 1

        # For editing fixtures, detect no-op baseline fallbacks via input.step volume delta.
        edit_tag = "-"
        in_step = Path("work") / root.name / f"{fid}_in" / "input.step"
        if in_step.exists():
            try:
                vol_in = float(abs(load_solid(in_step).volume))
                vol_out_tmp = float(abs(load_solid(out_step).volume))
                rel_dv = abs(vol_out_tmp - vol_in) / max(vol_in, 1e-6)
                entry["vol_in_mm3"] = round(vol_in, 2)
                entry["vol_delta_vs_input_mm3"] = round(vol_out_tmp - vol_in, 2)
                edit_tag = "NO-OP" if rel_dv < 1e-5 else "EDITED"
                entry["edit_status"] = edit_tag
            except Exception:
                edit_tag = "?"

        if not ref_step.exists():
            print(f"{fid:>4}  {gate_str:<4}  {edit_tag:<6}  {'n/a':>6}  {'-':>6}  {'-':>6}  {'-':>6}  {'-':>6}  {'-':>7}  no >0.9899 ref GT")
            report["fixtures"][fid] = entry
            continue

        metrics = score_pair(out_step, ref_step)
        entry.update(metrics)
        scored_cnt += 1
        eff_shape = metrics["indicative_shape"] if gate_ok else 0.0
        shapes.append(eff_shape)

        viou_s = f"{metrics['vol_iou_voxel']:6.3f}" if metrics["vol_iou_voxel"] is not None else "   n/a"
        ch_s = f"{metrics['norm_chamfer']:7.4f}" if metrics["norm_chamfer"] is not None else "    n/a"
        print(
            f"{fid:>4}  {gate_str:<4}  {edit_tag:<6}  {eff_shape:6.3f}  {metrics['f1_1pct_diag']:6.3f}  "
            f"{metrics['f1_2pct_diag']:6.3f}  {viou_s}  {metrics['vol_ratio']:6.3f}  {ch_s}  "
            f"{metrics['out_bbox_sorted_mm']} vs {metrics['gt_bbox_sorted_mm']}"
        )
        report["fixtures"][fid] = entry

    if shapes:
        mean_shape = sum(shapes) / len(shapes)
        report["summary"] = {
            "scored_fixtures": scored_cnt,
            "mean_indicative_shape": round(mean_shape, 4),
            "valid_count": valid_cnt if not args.skip_gate else None,
        }
        print("-" * 100)
        print(f"Mean indicative shape across {scored_cnt} pseudo-GT fixtures: {mean_shape:.3f}")

    out_json = root / "local_scores.json"
    out_json.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Saved: {out_json}")


if __name__ == "__main__":
    main()
