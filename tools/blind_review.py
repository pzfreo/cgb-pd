#!/usr/bin/env python3
"""Blind 2-candidate reviewer & targeted fixer for cgb-pd sweeps.

Takes two independent sweep result directories (run_a, run_b) over a shared
fixture list, anonymizes them as Candidate A and Candidate B (deterministically
or randomly swappable, never exposing model or run names to the reviewer),
pre-computes partup info/audit/diff + sheet/bottom renders, and runs a fresh
isolated Claude Code reviewer (zero MCP, zero plugins) that picks A, picks B,
or produces a verified pure-Partdown FIX.

Usage:
  python3 tools/blind_review.py <fixtures_file> <run_a_dir> <run_b_dir> <out_run_name> \
      [--reviewer-model claude-opus-5-6:high] [--jobs 3] [--partup .partup/bin/partup]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "harness"))

from readings import pair_for_runs  # noqa: E402

FATAL_AUDIT_CODES = frozenset({
    "solid_invalid",
    "self_intersection",
    "open_mesh_edges",
    "non_manifold_mesh_edges",
    "non_manifold_mesh_vertices",
    "untriangulated_faces",
    "fine_tessellation_failed",
})


def _run_json(cmd: list[str], cwd: Path | None = None, timeout: int = 180) -> dict:
    try:
        out = subprocess.check_output(cmd, cwd=cwd, text=True, stderr=subprocess.PIPE, timeout=timeout)
        return json.loads(out)
    except Exception as e:
        return {"error": str(e)}


class PartupSession:
    """Persistent `partup session` client keeping STEP/B-rep/tessellation warm in memory."""

    def __init__(self, partup_bin: Path, max_cache_mb: int = 512, timeout: int = 300) -> None:
        self.partup_bin = partup_bin
        self.max_cache_mb = max_cache_mb
        self.timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0

    def __enter__(self) -> "PartupSession":
        self._proc = subprocess.Popen(
            [str(self.partup_bin), "session", "--max-cache-mb", str(self.max_cache_mb)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
            if self._proc.stdout and not self._proc.stdout.closed:
                self._proc.stdout.close()
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            self._proc = None

    def call(self, op: str, params: dict | None = None) -> dict:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("PartupSession is not open")
        self._req_id += 1
        req: dict[str, Any] = {"id": f"r{self._req_id}", "op": op}
        if params is not None:
            req["params"] = params
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError(f"partup session EOF during op={op}")
        resp = json.loads(line)
        return resp.get("result", resp)

    def load_step(
        self,
        step_path: Path,
        renders: list[dict] | None = None,
        audit: bool = True,
    ) -> dict:
        src = f'partdown 2\npart "Eval" {{\n  s = import("{step_path.name}")\n}}\n'
        params: dict[str, Any] = {
            "base_dir": str(step_path.parent),
            "source": src,
            "audit": audit,
            "compact": True,
            "force": True,
        }
        if renders:
            params["renders"] = renders
        return self.call("build_verify_render", params)

    def diff_results(
        self,
        a_result_id: str,
        b_result_id: str,
        render: dict | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "a_result_id": a_result_id,
            "b_result_id": b_result_id,
            "compact": True,
            "force": True,
        }
        if render is not None:
            params["render"] = render
        return self.call("diff", params)


def _compact_audit(aud: dict | None, baseline_fatal_codes: set[str] | None = None) -> dict:
    if not isinstance(aud, dict):
        return {"error": "missing audit"}
    if "error" in aud and "command" not in aud and "solid_valid" not in aud:
        return aud
    warns = aud.get("warnings") or []
    errs = aud.get("errors") or []
    fatal_codes: set[str] = set()
    warn_codes: list[str] = []
    for w in warns:
        if isinstance(w, dict):
            code = str(w.get("code") or "")
            if code:
                warn_codes.append(code)
            if w.get("severity") == "error" or code in FATAL_AUDIT_CODES:
                fatal_codes.add(code or "fatal_warning")
        elif isinstance(w, str):
            warn_codes.append(w)
            if w in FATAL_AUDIT_CODES:
                fatal_codes.add(w)
    if aud.get("solid_valid") is False:
        fatal_codes.add("solid_invalid")
    for e in errs:
        code = str(e.get("code") or e.get("message") or "error") if isinstance(e, dict) else str(e)
        fatal_codes.add(code)

    out: dict[str, Any] = {
        "ok": aud.get("ok", True),
        "passed": aud.get("passed"),
        "solid_valid": aud.get("solid_valid"),
        "solids": aud.get("solids"),
        "faces": aud.get("faces"),
        "topology": aud.get("topology"),
        "error_count": len(errs),
        "fatal_codes": sorted(fatal_codes),
        "warning_count": len(warns),
        "warnings": warn_codes[:10],
    }
    if errs:
        out["errors"] = [(e.get("message") or e.get("code")) if isinstance(e, dict) else str(e) for e in errs[:6]]
    if baseline_fatal_codes is not None:
        out["new_fatal_codes"] = sorted(fatal_codes - baseline_fatal_codes)
    return out


def _trim_analysis_item(item: Any) -> Any:
    if isinstance(item, dict):
        trimmed: dict[str, Any] = {}
        for k, v in item.items():
            if isinstance(v, list):
                trimmed[k] = v[:4]
            elif isinstance(v, str) and len(v) > 160:
                trimmed[k] = v[:157] + "..."
            else:
                trimmed[k] = v
        return trimmed
    if isinstance(item, str) and len(item) > 160:
        return item[:157] + "..."
    return item


def _compact_diff(d: dict) -> dict:
    if "error" in d and "command" not in d and "unchanged" not in d:
        return d
    an = d.get("analysis")
    if isinstance(an, list):
        an = [_trim_analysis_item(x) for x in an[:5]]
    elif isinstance(an, dict):
        an = {
            k: ([_trim_analysis_item(x) for x in v[:4]] if isinstance(v, list) else v)
            for k, v in an.items()
        }
    return {
        "ok": d.get("ok"),
        "unchanged": d.get("unchanged"),
        "delta_volume_mm3": d.get("delta_volume_mm3"),
        "delta_faces": d.get("delta_faces"),
        "delta_solids": d.get("delta_solids"),
        "delta_bbox_min_mm": d.get("delta_bbox_min_mm"),
        "delta_bbox_max_mm": d.get("delta_bbox_max_mm"),
        "changed_region_bbox_mm": d.get("changed_region_bbox_mm"),
        "added_surface_count": d.get("added_surface_count"),
        "removed_surface_count": d.get("removed_surface_count"),
        "analysis": an,
    }


def _candidate_quality_key(cinfo: dict, step_path: Path, is_edit: bool) -> tuple:
    """Lower tuple is better when tie-breaking two geometrically identical candidates."""
    aud = cinfo.get("audit") or {}
    warn_cnt = int(aud.get("warning_count") or 0)
    pose_pen = 0
    if not is_edit:
        bmin = cinfo.get("bbox_min_mm")
        dims = cinfo.get("dimensions_mm")
        if isinstance(bmin, list) and len(bmin) == 3:
            if abs(float(bmin[2])) > 0.05:
                pose_pen += 2
        if isinstance(dims, list) and len(dims) == 3:
            dx, dy, dz = float(dims[0]), float(dims[1]), float(dims[2])
            if dy < 0.75 * min(dx, dz):
                pose_pen += 1
    faces = int(cinfo.get("faces") or 10**9)
    sz = step_path.stat().st_size if step_path.exists() else 10**12
    return (warn_cnt, pose_pen, faces, sz)


def _load_validity_manifest(run_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Load per-fixture post-hoc validity gate results from results/<run>/manifest.json if present."""
    if run_dir is None:
        return {}
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        return {}
    try:
        data = json.loads(mpath.read_text())
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for fid, entry in (data.get("fixtures") or {}).items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("proxy_status")
        if status in ("PASS", "FAIL", "ERROR"):
            out[str(fid)] = {
                "valid": status == "PASS",
                "status": status,
                "reasons": list(entry.get("proxy_reasons") or []),
                "engine": entry.get("proxy_gate_engine"),
            }
    return out


def check_unanimous_fast_pick(
    bundle: dict,
    step_a: Path,
    step_b: Path,
) -> tuple[str, str] | None:
    """Return ('PICK_A'|'PICK_B', reason) when both editing candidates are identical and clean.

    Restricted strictly to editing tasks (where `input.step` anchors 3D coordinate frame and
    handedness); generation tasks always run visual LLM review against `input.png` to catch
    shared 3rd-angle chirality/mirror flips.
    """
    if bundle.get("task_type") != "editing":
        return None
    cands = bundle.get("candidates") or {}
    ca = cands.get("cand_a") or {}
    cb = cands.get("cand_b") or {}
    cc = cands.get("cand_c") or {}
    if not (ca.get("present") and cb.get("present")):
        return None
    ab = bundle.get("diff_a_vs_b") or {}
    if ab.get("ok") is not True or ab.get("unchanged") is not True:
        return None
    if cc.get("present"):
        ac = bundle.get("diff_a_vs_c") or {}
        if ac.get("ok") is not True or ac.get("unchanged") is not True:
            return None

    is_edit = True
    present_cands = [ca, cb, *([cc] if cc.get("present") else [])]
    for c in present_cands:
        if c.get("cgb_valid") is False:
            return None
        if (c.get("solids") or 0) < 1:
            return None
        aud = c.get("audit") or {}
        if int(aud.get("error_count") or 0) > 0:
            return None
        if is_edit and "new_fatal_codes" in aud:
            # For editing, `new_fatal_codes` already includes `solid_invalid` if newly introduced
            # while ignoring pre-existing `input.step` audit warnings.
            if aud.get("new_fatal_codes"):
                return None
        else:
            if aud.get("solid_valid") is False or aud.get("fatal_codes"):
                return None

    if is_edit:
        da = ca.get("diff_from_input") or {}
        if da.get("ok") is not True or da.get("unchanged") is not False:
            return None

    ka = _candidate_quality_key(ca, step_a, is_edit)
    kb = _candidate_quality_key(cb, step_b, is_edit)
    pick = "PICK_A" if ka <= kb else "PICK_B"
    reason = (
        f"Unanimous fast-path: Candidate A and Candidate B are geometrically identical "
        f"(partup diff unchanged=true, zero new fatal audit defects). Selected {pick} "
        f"by deterministic quality tie-break (warnings/pose/faces/size: A={ka}, B={kb})."
    )
    return pick, reason


def _is_candidate_clean(c: dict, is_edit: bool) -> bool:
    if not c.get("present") or (c.get("solids") or 0) < 1:
        return False
    if c.get("cgb_valid") is False:
        return False
    aud = c.get("audit") or {}
    if int(aud.get("error_count") or 0) > 0:
        return False
    if is_edit and "new_fatal_codes" in aud:
        if aud.get("new_fatal_codes"):
            return False
    else:
        if aud.get("solid_valid") is False or aud.get("fatal_codes"):
            return False
    return True


def classify_disagreement(
    info_a: dict,
    info_b: dict,
    diff_ab: dict,
    *,
    vol_pct_thresh: float = 1.0,
    bbox_mm_thresh: float = 0.5,
) -> tuple[bool, list[str]]:
    """Return (is_material_disagreement, reasons) between two candidate STEP infos + diff."""
    reasons: list[str] = []
    if diff_ab.get("ok") is True and diff_ab.get("unchanged") is True:
        return False, []
    sol_a, sol_b = info_a.get("solids"), info_b.get("solids")
    if sol_a != sol_b or (sol_a or 0) != 1:
        reasons.append(f"solids({sol_a} vs {sol_b})")
    gen_a = (info_a.get("topology") or {}).get("genus")
    gen_b = (info_b.get("topology") or {}).get("genus")
    if gen_a is not None and gen_b is not None and gen_a != gen_b:
        reasons.append(f"genus({gen_a} vs {gen_b})")
    va = float(info_a.get("volume_mm3") or 0.0)
    vb = float(info_b.get("volume_mm3") or 0.0)
    if max(va, vb) > 0:
        vpct = abs(vb - va) / max(va, vb) * 100.0
        if vpct > vol_pct_thresh:
            reasons.append(f"vol({vpct:.2f}%)")
    da = info_a.get("dimensions_mm")
    db = info_b.get("dimensions_mm")
    if isinstance(da, list) and isinstance(db, list) and len(da) == 3 and len(db) == 3:
        max_dim_diff = max(abs(x - y) for x, y in zip(sorted(da), sorted(db)))
        if max_dim_diff > bbox_mm_thresh:
            reasons.append(f"dims({max_dim_diff:.2f}mm)")
    return bool(reasons), reasons


def compute_tiebreak_consensus(
    bundle: dict,
    *,
    vol_pct_thresh: float = 0.25,
    bbox_mm_thresh: float = 0.5,
) -> dict[str, Any] | None:
    """Summarize 2-of-3 geometric agreement among clean (A, B, C) candidates for the reviewer.

    Never auto-skips the LLM reviewer (so the reviewer can still verify printed hole counts and
    3rd-angle chirality against the spec), while giving a clear 2-of-3 signal on scope ties.
    """
    cands = bundle.get("candidates") or {}
    cc = cands.get("cand_c") or {}
    if not cc.get("present"):
        return None
    is_edit = (bundle.get("task_type") == "editing")
    clean = {
        k: cands[k]
        for k in ("cand_a", "cand_b", "cand_c")
        if k in cands and _is_candidate_clean(cands[k], is_edit)
    }
    pairs: list[tuple[str, str, str]] = [
        ("cand_a", "cand_b", "A_and_B"),
        ("cand_a", "cand_c", "A_and_C"),
        ("cand_b", "cand_c", "B_and_C"),
    ]
    close_pairs: list[str] = []
    pair_metrics: dict[str, dict[str, Any]] = {}
    for k1, k2, tag in pairs:
        if k1 not in clean or k2 not in clean:
            continue
        c1, c2 = clean[k1], clean[k2]
        v1 = float(c1.get("volume_mm3") or 0.0)
        v2 = float(c2.get("volume_mm3") or 0.0)
        if max(v1, v2) <= 0:
            continue
        vpct = abs(v1 - v2) / max(v1, v2) * 100.0
        g1 = (c1.get("topology") or {}).get("genus")
        g2 = (c2.get("topology") or {}).get("genus")
        d1 = c1.get("dimensions_mm")
        d2 = c2.get("dimensions_mm")
        max_dd = (
            max(abs(x - y) for x, y in zip(sorted(d1), sorted(d2)))
            if isinstance(d1, list) and isinstance(d2, list) and len(d1) == 3 and len(d2) == 3
            else 999.0
        )
        pair_metrics[tag] = {
            "vol_diff_pct": round(vpct, 4),
            "max_dim_diff_mm": round(max_dd, 4),
            "same_genus": (g1 == g2),
        }
        if vpct <= vol_pct_thresh and max_dd <= bbox_mm_thresh and g1 == g2:
            close_pairs.append(tag)

    majority: str | None = None
    if len(close_pairs) == 1:
        majority = close_pairs[0]
    summary: dict[str, Any] = {
        "clean_candidates": sorted(clean.keys()),
        "close_pairs": close_pairs,
        "majority_pair": majority,
        "pair_metrics": pair_metrics,
    }
    bundle["tiebreak_consensus"] = summary
    return summary


def check_tiebreak_consensus(
    bundle: dict,
    step_c: Path,
    step_a: Path,
    step_b: Path,
    partup_bin: Path,
    tmp_work: Path,
    cgb_valid_c: bool | None = None,
) -> tuple[str, str] | None:
    """Compute 3-way consensus metadata; fast-pick PICK_C ONLY when both A and B fail validity/audit and C is clean."""
    if not (step_c.exists() and step_c.stat().st_size > 0):
        return None
    if cgb_valid_c is False:
        bundle["tiebreak"] = {"present": True, "cgb_valid": False}
        return None
    is_edit = (bundle.get("task_type") == "editing")
    cands = bundle.get("candidates") or {}
    ca = cands.get("cand_a") or {}
    cb = cands.get("cand_b") or {}
    cc = cands.get("cand_c") or {}
    clean_a = _is_candidate_clean(ca, is_edit)
    clean_b = _is_candidate_clean(cb, is_edit)
    clean_c = _is_candidate_clean(cc, is_edit) if cc.get("present") else (cgb_valid_c is True)
    compute_tiebreak_consensus(bundle)
    if not (clean_a or clean_b):
        if clean_c and cgb_valid_c is not False:
            bundle["tiebreak"] = {"present": True, "cgb_valid": cgb_valid_c, "only_valid_candidate": True}
            return (
                "PICK_C",
                "Tie-break validity rescue: both Candidate A and Candidate B failed audit/validity checks "
                "while Candidate C passed audit and the CADGenBench validity gate.",
            )
        return None
    return None


def list_disagreements(
    fids: list[str],
    run_a: Path,
    run_b: Path,
    partup_bin: Path,
    out_file: Path,
    jobs: int = 4,
) -> int:
    """Inspect A vs B locally (0 LLM tokens) and write material-disagreement fixture IDs to out_file.

    If `results/<run>/manifest.json` exists (generated by `package_submission.py` using
    `cadgenbench.common.validity.validate_step`), any fixture where A or B failed validity
    is automatically flagged as a material disagreement even when `partup info` matches.
    """
    val_a = _load_validity_manifest(run_a)
    val_b = _load_validity_manifest(run_b)
    if val_a or val_b:
        print(
            f"Loaded post-hoc validity manifests: run_a={len(val_a)} entries, run_b={len(val_b)} entries",
            flush=True,
        )

    def _one(fid: str) -> tuple[str, bool, list[str]]:
        pa = run_a / fid / "output.step"
        pb = run_b / fid / "output.step"
        if not (pa.exists() and pb.exists()):
            return fid, True, ["missing_output"]
        val_reasons: list[str] = []
        va_entry = val_a.get(fid)
        vb_entry = val_b.get(fid)
        if va_entry and not va_entry["valid"]:
            val_reasons.append(f"cgb_invalid(A:{va_entry['status']})")
        if vb_entry and not vb_entry["valid"]:
            val_reasons.append(f"cgb_invalid(B:{vb_entry['status']})")
        ia = _run_json([str(partup_bin), "info", str(pa), "--json", "--compact"], REPO_ROOT)
        ib = _run_json([str(partup_bin), "info", str(pb), "--json", "--compact"], REPO_ROOT)
        # Fast path: info alone determines all material-disagreement criteria (solids, genus, vol >1%, dims >0.5mm)
        is_dis, reasons = classify_disagreement(ia, ib, {"ok": True, "unchanged": False})
        all_reasons = val_reasons + reasons
        return fid, bool(all_reasons) or is_dis, all_reasons

    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        futs = {ex.submit(_one, fid): fid for fid in fids}
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            rows.append(res)
            if res[1]:
                print(f"  [DISAGREE] [{res[0]}] {', '.join(res[2])}", flush=True)
    rows.sort(key=lambda r: int(r[0]))
    dis = [r for r in rows if r[1]]
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(r[0] for r in dis) + ("\n" if dis else ""))
    print(f"Disagreement scan ({run_a.name} vs {run_b.name}): {len(dis)}/{len(rows)} material disagreements -> {out_file}")
    return 0


def order_fixtures_lpt(fids: list[str], run_a: Path, run_b: Path) -> list[str]:
    """Longest-Processing-Time-First scheduling: heavy editing fixtures first, then heavy generation."""
    def weight(fid: str) -> tuple[int, int, int]:
        is_edit = 1 if int(fid) >= 200 else 0
        max_sz = 0
        for d in (run_a, run_b):
            p = d / fid / "output.step"
            if p.exists():
                max_sz = max(max_sz, p.stat().st_size)
        in_p = REPO_ROOT / "work" / run_a.name / f"{fid}_in" / "input.step"
        if in_p.exists():
            max_sz = max(max_sz, in_p.stat().st_size)
        return (is_edit, max_sz, int(fid))

    return sorted(fids, key=weight, reverse=True)


def _find_agy() -> Path:
    p = shutil.which("agy")
    if p:
        return Path(p)
    raise RuntimeError("agy binary not found on PATH")


def _parse_agy_model(spec: str) -> tuple[str, str]:
    m = spec.removeprefix("agy/")
    eff = ""
    if ":" in m:
        base, eff = m.split(":", 1)
        m = f"{base}-{eff}"
    else:
        for suf in ("xhigh", "max", "high", "medium", "low"):
            if m.endswith(f"-{suf}"):
                eff = suf
                break
    return m, eff


def _get_agy_mcp_status() -> dict[str, bool]:
    out = subprocess.check_output(["agy", "mcp", "list"], text=True, stderr=subprocess.DEVNULL)
    st: dict[str, bool] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] in ("enabled", "disabled"):
            st[parts[0]] = (parts[2] == "enabled")
    return st


def _set_agy_mcp(name: str, enabled: bool) -> None:
    subprocess.run(
        ["agy", "mcp", "enable" if enabled else "disable", name],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _find_codex() -> Path:
    p = shutil.which("codex")
    if p:
        return Path(p)
    raise RuntimeError("codex binary not found on PATH")


def _is_codex_model(spec: str) -> bool:
    return spec.startswith(("gpt-", "o3", "o4"))


def _find_claude() -> Path:
    p = shutil.which("claude")
    if p:
        return Path(p)
    home_p = Path.home() / ".local" / "bin" / "claude"
    if home_p.is_file() and os.access(home_p, os.X_OK):
        return home_p
    raise RuntimeError("claude binary not found on PATH or ~/.local/bin/claude")


def _precompute_bundle_session(
    fid: str,
    tmp_work: Path,
    is_edit: bool,
    partup_bin: Path,
) -> dict:
    """Warm-cache pre-compute via one `partup session` (loads each STEP once)."""
    task_type = "editing" if is_edit else "generation"
    bundle: dict[str, Any] = {"fixture": fid, "task_type": task_type, "candidates": {}}
    res_ids: dict[str, str] = {}
    input_fatal_codes: set[str] | None = None
    in_rev: str | None = None

    with PartupSession(partup_bin, max_cache_mb=512) as sess:
        if is_edit and (tmp_work / "input.step").exists():
            in_res = sess.load_step(tmp_work / "input.step", renders=[], audit=True)
            if in_res.get("ok"):
                in_rev = in_res.get("result_id")
                in_aud = _compact_audit(in_res.get("audit"))
                bundle["input_audit"] = in_aud
                input_fatal_codes = set(in_aud.get("fatal_codes") or [])

        cand_labels = ["cand_a", "cand_b"]
        if (tmp_work / "cand_c" / "output.step").exists():
            cand_labels.append("cand_c")
        for label in cand_labels:
            step = tmp_work / label / "output.step"
            if not step.exists():
                bundle["candidates"][label] = {"present": False}
                continue
            renders: list[dict[str, Any]] = [
                {"view": "sheet", "output": str(tmp_work / f"{label}_sheet.png"), "force": True, "inline_base64": False},
                {"view": "bottom", "output": str(tmp_work / f"{label}_bottom.png"), "force": True, "inline_base64": False},
            ]
            if not is_edit:
                renders.append({
                    "view": "sheet",
                    "line_art": True,
                    "hidden_lines": True,
                    "grid": True,
                    "output": str(tmp_work / f"{label}_lineart.png"),
                    "force": True,
                    "inline_base64": False,
                })
            res = sess.load_step(step, renders=renders, audit=True)
            if not res.get("ok"):
                raise RuntimeError(f"session load_step failed for {label}: {res.get('errors')}")
            if res.get("result_id"):
                res_ids[label] = res["result_id"]
            aud = _compact_audit(res.get("audit"), baseline_fatal_codes=input_fatal_codes)
            bundle["candidates"][label] = {
                "present": True,
                "dimensions_mm": res.get("dimensions_mm"),
                "bbox_min_mm": res.get("bbox_min_mm"),
                "bbox_max_mm": res.get("bbox_max_mm"),
                "volume_mm3": res.get("volume_mm3"),
                "faces": res.get("faces"),
                "solids": res.get("solids"),
                "topology": res.get("topology"),
                "audit": aud,
            }

        ab_unchanged = False
        if "cand_a" in res_ids and "cand_b" in res_ids:
            ab_res = sess.diff_results(
                res_ids["cand_a"],
                res_ids["cand_b"],
                render={"view": "sheet", "output": str(tmp_work / "diff_a_vs_b.png"), "force": True, "inline_base64": False},
            )
            bundle["diff_a_vs_b"] = _compact_diff(ab_res)
            ab_unchanged = bool(ab_res.get("ok") and ab_res.get("unchanged") is True)
        if ab_unchanged and "cand_a" in res_ids and "cand_c" in res_ids:
            ac_res = sess.diff_results(
                res_ids["cand_a"],
                res_ids["cand_c"],
                render={"view": "sheet", "output": str(tmp_work / "diff_a_vs_c.png"), "force": True, "inline_base64": False},
            )
            bundle["diff_a_vs_c"] = _compact_diff(ac_res)

        if is_edit and in_rev:
            if "cand_a" in res_ids:
                da_res = sess.diff_results(
                    in_rev,
                    res_ids["cand_a"],
                    render={"view": "sheet", "output": str(tmp_work / "cand_a_diff.png"), "force": True, "inline_base64": False},
                )
                bundle["candidates"]["cand_a"]["diff_from_input"] = _compact_diff(da_res)
            if "cand_b" in res_ids:
                if ab_unchanged and "cand_a" in res_ids:
                    if (tmp_work / "cand_a_diff.png").exists():
                        shutil.copy2(tmp_work / "cand_a_diff.png", tmp_work / "cand_b_diff.png")
                    bundle["candidates"]["cand_b"]["diff_from_input"] = {"same_as_cand_a": True}
                else:
                    db_res = sess.diff_results(
                        in_rev,
                        res_ids["cand_b"],
                        render={"view": "sheet", "output": str(tmp_work / "cand_b_diff.png"), "force": True, "inline_base64": False},
                    )
                    bundle["candidates"]["cand_b"]["diff_from_input"] = _compact_diff(db_res)
            if "cand_c" in res_ids:
                dc_res = sess.diff_results(
                    in_rev,
                    res_ids["cand_c"],
                    render={"view": "sheet", "output": str(tmp_work / "cand_c_diff.png"), "force": True, "inline_base64": False},
                )
                bundle["candidates"]["cand_c"]["diff_from_input"] = _compact_diff(dc_res)

    return bundle


def _precompute_bundle_cli(
    fid: str,
    tmp_work: Path,
    is_edit: bool,
    partup_bin: Path,
) -> dict:
    """Legacy cold-CLI fallback pre-compute for partup versions without `session`."""
    task_type = "editing" if is_edit else "generation"
    bundle: dict[str, Any] = {"fixture": fid, "task_type": task_type, "candidates": {}}
    input_fatal_codes: set[str] | None = None
    if is_edit and (tmp_work / "input.step").exists():
        in_aud = _compact_audit(_run_json([str(partup_bin), "audit", str(tmp_work / "input.step"), "--json", "--compact"]))
        bundle["input_audit"] = in_aud
        input_fatal_codes = set(in_aud.get("fatal_codes") or [])

    cand_labels = ["cand_a", "cand_b"]
    if (tmp_work / "cand_c" / "output.step").exists():
        cand_labels.append("cand_c")
    for label in cand_labels:
        step = tmp_work / label / "output.step"
        if not step.exists():
            bundle["candidates"][label] = {"present": False}
            continue
        info = _run_json([str(partup_bin), "info", str(step), "--json", "--compact"])
        audit = _compact_audit(
            _run_json([str(partup_bin), "audit", str(step), "--json", "--compact"]),
            baseline_fatal_codes=input_fatal_codes,
        )
        subprocess.run(
            [str(partup_bin), "render", str(step), "--json", "--force",
             "-o", str(tmp_work / f"{label}_sheet.png"), "--view", "sheet"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
        )
        subprocess.run(
            [str(partup_bin), "render", str(step), "--json", "--force",
             "-o", str(tmp_work / f"{label}_bottom.png"), "--view", "bottom"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
        )
        if not is_edit:
            subprocess.run(
                [str(partup_bin), "render", str(step), "--json", "--force",
                 "-o", str(tmp_work / f"{label}_lineart.png"), "--view", "sheet",
                 "--line-art", "--hidden-lines", "--grid"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
            )
        bundle["candidates"][label] = {
            "present": True,
            "dimensions_mm": info.get("dimensions_mm"),
            "bbox_min_mm": info.get("bbox_min_mm"),
            "bbox_max_mm": info.get("bbox_max_mm"),
            "centroid_mm": info.get("centroid_mm"),
            "volume_mm3": info.get("volume_mm3"),
            "faces": info.get("faces"),
            "solids": info.get("solids"),
            "topology": info.get("topology"),
            "audit": audit,
        }

    ab_unchanged = False
    if (tmp_work / "cand_a/output.step").exists() and (tmp_work / "cand_b/output.step").exists():
        ab_cmd = [
            str(partup_bin), "diff",
            str(tmp_work / "cand_a/output.step"),
            str(tmp_work / "cand_b/output.step"),
            "--json", "--compact", "--render", str(tmp_work / "diff_a_vs_b.png"), "--view", "sheet", "--force",
        ]
        ab_res = _run_json(ab_cmd)
        if "error" in ab_res and "command" not in ab_res:
            ab_res = _run_json([
                str(partup_bin), "diff",
                str(tmp_work / "cand_a/output.step"),
                str(tmp_work / "cand_b/output.step"),
                "--json",
            ])
        bundle["diff_a_vs_b"] = _compact_diff(ab_res)
        ab_unchanged = bool(ab_res.get("ok") and ab_res.get("unchanged") is True)
    if ab_unchanged and (tmp_work / "cand_a/output.step").exists() and (tmp_work / "cand_c/output.step").exists():
        ac_cmd = [
            str(partup_bin), "diff",
            str(tmp_work / "cand_a/output.step"),
            str(tmp_work / "cand_c/output.step"),
            "--json", "--compact", "--render", str(tmp_work / "diff_a_vs_c.png"), "--view", "sheet", "--force",
        ]
        ac_res = _run_json(ac_cmd)
        if "error" in ac_res and "command" not in ac_res:
            ac_res = _run_json([
                str(partup_bin), "diff",
                str(tmp_work / "cand_a/output.step"),
                str(tmp_work / "cand_c/output.step"),
                "--json",
            ])
        bundle["diff_a_vs_c"] = _compact_diff(ac_res)

    if is_edit and (tmp_work / "input.step").exists():
        for label in cand_labels:
            step = tmp_work / label / "output.step"
            if not step.exists():
                continue
            if label == "cand_b" and ab_unchanged and (tmp_work / "cand_a_diff.png").exists():
                shutil.copy2(tmp_work / "cand_a_diff.png", tmp_work / "cand_b_diff.png")
                bundle["candidates"][label]["diff_from_input"] = {"same_as_cand_a": True}
                continue
            diff_cmd = [
                str(partup_bin), "diff", str(tmp_work / "input.step"), str(step),
                "--json", "--compact", "--render", str(tmp_work / f"{label}_diff.png"), "--view", "sheet", "--force",
            ]
            diff_res = _run_json(diff_cmd)
            if "error" in diff_res and "command" not in diff_res:
                diff_res = _run_json([str(partup_bin), "diff", str(tmp_work / "input.step"), str(step), "--json"])
            bundle["candidates"][label]["diff_from_input"] = _compact_diff(diff_res)
    return bundle


def assign_slots(fid: str, run_a: Path, run_b: Path, third: Path | None, alternate: bool) -> dict[str, Path]:
    """Which run goes in each anonymous slot.

    A and B swap by fixture parity. An alternate reading rotates through all three slots, as a
    fixed slot C would show the reviewer which candidate it is.
    """
    if third is not None and alternate:
        runs = [run_a, run_b, third]
        turn = int(fid) % 3
        return dict(zip("ABC", runs[turn:] + runs[:turn]))
    a, b = (run_b, run_a) if int(fid) % 2 == 1 else (run_a, run_b)
    return {"A": a, "B": b, **({"C": third} if third is not None else {})}


def readings_spec(readings: list[dict[str, str]]) -> str:
    """The readings in play, for the reviewer: alphabetical, so the order says nothing."""
    listed = sorted({r["summary"] for r in readings if r.get("summary")})
    if len(listed) < 2:
        return ""
    return (
        "\n\nThis request can be read in more than one way, and the candidates were built to "
        "different readings on purpose. The readings, in no particular order:\n"
        + "\n".join(f"- {s}" for s in listed)
        + "\n\nSettle the reading first, from the request's words, the renders and what changing that one "
        "dimension would do in the original model. Then pick the candidate that builds it best. "
        "Candidates agreeing with each other is not evidence for their reading. Neither reading has to be "
        "right. Name the reading you chose in `reason`."
    )


def validate_alternate_meta(alternate_run: Path, run_a: Path, run_b: Path) -> str | None:
    """Return an error string if *alternate_run* does not match *run_a* (or the *run_a*/*run_b* pair)."""
    try:
        of = json.loads((alternate_run / "run_meta.json").read_text()).get("alternate_of")
    except (OSError, ValueError, AttributeError):
        of = None
    name_a = run_a.resolve().name
    name_b = run_b.resolve().name
    if isinstance(of, str) and of == name_a:
        return None
    if isinstance(of, list) and (of == [name_a] or set(of) == {name_a, name_b}):
        return None
    return f"{alternate_run} holds second readings of {of!r}, not of run_a ({name_a!r})"


def select_third_run(
    fid: str,
    run_a: Path,
    run_b: Path,
    tiebreak_run: Path | None,
    alternate_run: Path | None,
) -> tuple[Path | None, bool]:
    """Return (third_run, is_alternate) for *fid* when optional 3rd runs are supplied."""
    has_alt = (
        alternate_run is not None
        and (alternate_run / fid / "output.step").is_file()
        and (alternate_run / fid / "output.step").stat().st_size > 0
    )
    has_tb = (
        tiebreak_run is not None
        and (tiebreak_run / fid / "output.step").is_file()
        and (tiebreak_run / fid / "output.step").stat().st_size > 0
    )
    if has_alt and has_tb:
        # Disagreements or validity failures belong to tiebreak_run; agreed edits use alternate_run.
        return tiebreak_run, False
    if has_alt:
        return alternate_run, True
    if has_tb:
        return tiebreak_run, False
    return None, False


def review_one(
    fid: str,
    run_a: Path,
    run_b: Path,
    out_run: str,
    reviewer_model: str,
    partup_bin: Path,
    resume: bool = False,
    unanimous_fast_path: bool = True,
    tiebreak_run: Path | None = None,
    alternate_run: Path | None = None,
) -> dict:
    work_root = REPO_ROOT / "work" / out_run
    res_dir = REPO_ROOT / "results" / out_run / fid
    log_dir = REPO_ROOT / "logs" / out_run
    in_dir = work_root / f"{fid}_in"
    real_work = work_root / f"{fid}_run"
    for d in (work_root, res_dir, log_dir, real_work):
        d.mkdir(parents=True, exist_ok=True)

    if resume and (res_dir / "decision.json").exists() and (res_dir / "output.step").exists() and (res_dir / "output.step").stat().st_size > 0:
        prev = json.loads((res_dir / "decision.json").read_text())
        print(f"[{fid}] RESUMED decision={prev.get('decision')} -> {prev.get('chosen_source')}", flush=True)
        return {"fixture": fid, "ok": True, **prev}

    is_codex = _is_codex_model(reviewer_model)
    is_agy = (not reviewer_model.startswith("claude-")) and (not is_codex)

    # Fetch original public fixture inputs (reusing local cache / candidate work dirs first)
    existing_in = None
    for cand_in in (
        REPO_ROOT / "work" / run_a.name / f"{fid}_in",
        REPO_ROOT / "work" / run_b.name / f"{fid}_in",
        REPO_ROOT / ".fixture_cache" / fid,
    ):
        if cand_in.is_dir():
            existing_in = cand_in
            break
    if existing_in is not None:
        if in_dir.exists():
            shutil.rmtree(in_dir)
        shutil.copytree(existing_in, in_dir)
    else:
        subprocess.run(
            ["uv", "run", "--with", "huggingface_hub", "python",
             str(REPO_ROOT / "harness" / "fetch_fixture.py"), fid, str(in_dir)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    # The third candidate: a tie-break (on disagreements/rescues), or another reading of an agreed edit.
    third_run, has_alternate = select_third_run(fid, run_a, run_b, tiebreak_run, alternate_run)
    slots = assign_slots(fid, run_a, run_b, third_run, has_alternate)
    slot_map = {letter: run.name for letter, run in slots.items()}

    tmp_work = Path(tempfile.mkdtemp(prefix=f"cgb_pd_review_{fid}_"))
    try:
        # Copy reference docs and original fixture inputs
        if (REPO_ROOT / "reference").is_dir():
            shutil.copytree(REPO_ROOT / "reference", tmp_work / "reference")
        for p in in_dir.iterdir():
            dst_p = tmp_work / p.name
            if p.is_dir():
                shutil.copytree(p, dst_p)
            else:
                shutil.copy2(p, dst_p)

        # Stage anonymous candidates (including optional 3rd tie-break candidate C and any sibling helper .part files)
        stage_pairs = [(f"cand_{letter.lower()}", run / fid) for letter, run in slots.items()]
        for label, src_dir in stage_pairs:
            cdir = tmp_work / label
            cdir.mkdir()
            if (src_dir / "output.step").exists():
                shutil.copy2(src_dir / "output.step", cdir / "output.step")
            for pfile in src_dir.glob("*.part"):
                shutil.copy2(pfile, cdir / pfile.name)

        is_edit = (tmp_work / "edit_description.txt").exists()
        task_type = "editing" if is_edit else "generation"

        # Pre-compute renders and geometric bundle via warm persistent `partup session` (fallback to cold CLI)
        try:
            bundle = _precompute_bundle_session(fid, tmp_work, is_edit, partup_bin)
        except Exception as e:
            print(f"[{fid}] partup session pre-compute fallback ({e})", flush=True)
            bundle = _precompute_bundle_cli(fid, tmp_work, is_edit, partup_bin)

        # Attach post-hoc CADGenBench validity manifest info anonymously
        active_tiebreak = third_run if (third_run is not None and not has_alternate) else None
        val_tiebreak = _load_validity_manifest(active_tiebreak).get(fid) if active_tiebreak is not None else None
        for letter, run in slots.items():
            label = f"cand_{letter.lower()}"
            v_entry = _load_validity_manifest(run).get(fid)
            if v_entry is not None and label in (bundle.get("candidates") or {}):
                bundle["candidates"][label]["cgb_valid"] = v_entry["valid"]
                if v_entry["reasons"]:
                    bundle["candidates"][label]["cgb_validity_reasons"] = v_entry["reasons"]

        (tmp_work / "review_bundle.json").write_text(json.dumps(bundle, separators=(",", ":")) + "\n")
        (tmp_work / "mcp_config.json").write_text('{"mcpServers":{}}\n')

        # Unanimous fast-path: skip LLM when all present candidates are geometrically identical and clean
        fast = (
            check_unanimous_fast_pick(bundle, tmp_work / "cand_a/output.step", tmp_work / "cand_b/output.step")
            if unanimous_fast_path
            else None
        )
        fast_tag = "unanimous_unchanged"
        if fast is None and active_tiebreak is not None:
            step_c = active_tiebreak / fid / "output.step"
            fast = check_tiebreak_consensus(
                bundle, step_c, tmp_work / "cand_a/output.step", tmp_work / "cand_b/output.step",
                partup_bin, tmp_work,
                cgb_valid_c=(val_tiebreak["valid"] if val_tiebreak is not None else None),
            )
            if fast is not None:
                fast_tag = "tiebreak_validity_rescue" if fast[0] == "PICK_C" else "tiebreak_2of3"
                (tmp_work / "review_bundle.json").write_text(json.dumps(bundle, separators=(",", ":")) + "\n")
            elif "tiebreak" in bundle or "tiebreak_consensus" in bundle:
                (tmp_work / "review_bundle.json").write_text(json.dumps(bundle, separators=(",", ":")) + "\n")
        if fast is not None:
            dec_code, reason = fast
            if dec_code == "PICK_C" and active_tiebreak is not None:
                chosen_source = active_tiebreak.name
                src_c = active_tiebreak / fid
                shutil.copy2(src_c / "output.step", tmp_work / "output.step")
                for pfile in src_c.glob("*.part"):
                    shutil.copy2(pfile, tmp_work / pfile.name)
            else:
                chosen_slot = "cand_a" if dec_code == "PICK_A" else "cand_b"
                chosen_source = slot_map["A" if dec_code == "PICK_A" else "B"]
                shutil.copy2(tmp_work / chosen_slot / "output.step", tmp_work / "output.step")
                for pfile in (tmp_work / chosen_slot).glob("*.part"):
                    shutil.copy2(pfile, tmp_work / pfile.name)
            decision: dict[str, Any] = {
                "decision": dec_code,
                "reason": reason,
                "flaws_a": [],
                "flaws_b": [],
                "fast_path": fast_tag,
                "slot_map": slot_map,
                "chosen_source": chosen_source,
                "reviewer_exit": 0,
            }
            (log_dir / f"{fid}.log").write_text(
                f"[00:00] {fast_tag} decision={dec_code} chosen_source={chosen_source}\n"
                f"[00:00] {reason}\n"
            )
            for fname in ("output.step", "model.part"):
                if (tmp_work / fname).exists():
                    shutil.copy2(tmp_work / fname, res_dir / fname)
            (res_dir / "decision.json").write_text(json.dumps(decision, indent=2) + "\n")
            shutil.rmtree(tmp_work / "reference", ignore_errors=True)
            shutil.rmtree(tmp_work / "_scratch", ignore_errors=True)
            for p in tmp_work.iterdir():
                dst = real_work / p.name
                if dst.exists():
                    if dst.is_dir():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                if p.is_dir():
                    shutil.copytree(p, dst)
                else:
                    shutil.copy2(p, dst)
            out_ok = (res_dir / "output.step").exists() and (res_dir / "output.step").stat().st_size > 0
            print(
                f"[{fid}] FAST-PICK decision={dec_code} -> {chosen_source} "
                f"({fast_tag}; output={'OK' if out_ok else 'MISSING'})",
                flush=True,
            )
            return {"fixture": fid, "ok": out_ok, **decision}

        if (not is_agy) and (not is_codex) and os.environ.get("CGB_DISABLE_QUOTA_GATE", "0") != "1" and os.environ.get("CGB_CLAUDE_USE_API_KEY", "0") != "1":
            qgate = REPO_ROOT / "harness" / "quota_gate_claude.sh"
            if qgate.is_file():
                with open(work_root / "quota_gate.log", "a") as qlog:
                    subprocess.run([str(qgate), fid, str(work_root)], stdout=qlog, stderr=qlog)

        # Build reviewer prompt
        tmpl = (REPO_ROOT / "harness" / "prompt_reviewer.txt").read_text()
        out_path = str(tmp_work / "output.step")
        if is_edit:
            edit_txt = (tmp_work / "edit_description.txt").read_text().strip()
            task_spec = f"Requested edit to `input.step`:\n> {edit_txt}"
            if has_alternate:
                task_spec += readings_spec(pair_for_runs([run_a, run_b], fid))
            in_summary = "input.step, renders/ (iso, front, top, right), edit_description.txt"
        else:
            imgs = sorted(p.name for p in tmp_work.glob("input*.png"))
            task_spec = f"Reproduce the part accurately from dimensioned drawing(s): {', '.join(imgs)}."
            in_summary = ", ".join(imgs)

        prompt_text = (
            tmpl.replace("{TASK_TYPE}", task_type)
            .replace("{TASK_SPEC}", task_spec)
            .replace("{INPUT_SUMMARY}", in_summary)
            .replace("{OUTPUT}", out_path)
            .replace("{PARTUP}", str(partup_bin))
        )
        stream_path = tmp_work / "stream.jsonl"
        env = os.environ.copy()
        env["PATH"] = f"{partup_bin.parent}:{env.get('PATH', '')}"

        stdin_bytes: bytes | None = None
        if is_codex:
            codex_bin = _find_codex()
            model_id = reviewer_model
            effort_args: list[str] = []
            if ":" in reviewer_model:
                model_id, eff = reviewer_model.split(":", 1)
                effort_args = ["-c", f'model_reasoning_effort="{eff}"']
            stderr_path = tmp_work / "codex.stderr"
            img_args: list[str] = []
            if is_edit:
                for iname in ("iso.png", "front.png", "top.png", "right.png"):
                    ip = tmp_work / "renders" / iname
                    if ip.exists():
                        img_args.extend(["-i", str(ip)])
            else:
                for ip in sorted(tmp_work.glob("input*.png")):
                    img_args.extend(["-i", str(ip)])
            for rname in (
                "cand_a_sheet.png",
                "cand_b_sheet.png",
                "cand_c_sheet.png",
                "diff_a_vs_b.png",
                "diff_a_vs_c.png",
                "cand_a_diff.png",
                "cand_b_diff.png",
                "cand_c_diff.png",
            ):
                rp = tmp_work / rname
                if rp.exists():
                    img_args.extend(["-i", str(rp)])
            full_prompt = (
                f"Workspace: {tmp_work}. Input drawings/renders and candidate sheet/diff PNGs are attached and also on disk. "
                f"Use view_image for any additional PNGs (bottom, lineart, diff, or newly rendered views), shell/file tools to "
                f"inspect review_bundle.json and model.part files, write model.part and decision.json, copy files, or run {partup_bin}.\n\n"
                + prompt_text
            )
            cmd = [
                str(codex_bin),
                "exec",
                "--ignore-user-config",
                "--ignore-rules",
                "--ephemeral",
                "--skip-git-repo-check",
                "-m", model_id,
                *effort_args,
                "-s", "workspace-write",
                "-C", str(tmp_work),
                "--add-dir", str(partup_bin.parent),
                *img_args,
                "--json",
                "-",
            ]
            stdin_bytes = (full_prompt + "\n").encode("utf-8")
            filter_script = REPO_ROOT / "harness" / "stream_filter_codex.py"
        elif is_agy:
            agy_bin = _find_agy()
            model_id, eff = _parse_agy_model(reviewer_model)
            effort_args = ["--effort", eff] if eff else []
            stderr_path = tmp_work / "agy.stderr"
            full_prompt = (
                f"Workspace: {tmp_work}. Use read_file to inspect PNGs, model.part files, and review_bundle.json; "
                f"write_file/edit_file to write model.part and decision.json; run_command to copy files or run {partup_bin}.\n\n"
                + prompt_text
            )
            cmd = [
                str(agy_bin),
                "--print", full_prompt,
                "--mode", "accept-edits",
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--no-server",
                "--sandbox",
                "--add-dir", str(tmp_work),
                "--add-dir", str(partup_bin.parent),
                "--model", model_id,
                *effort_args,
                "--output-format", "stream-json",
                "--print-timeout", "25m",
            ]
            filter_script = REPO_ROOT / "harness" / "stream_filter_agy.py"
        else:
            claude_bin = _find_claude()
            model_id = reviewer_model
            effort_args = []
            if ":" in reviewer_model:
                model_id, eff = reviewer_model.split(":", 1)
                effort_args = ["--effort", eff]
            if env.get("CGB_CLAUDE_USE_API_KEY", "0") != "1":
                env.pop("ANTHROPIC_API_KEY", None)
            stderr_path = tmp_work / "claude.stderr"
            full_prompt = (
                f"Workspace: {tmp_work}. Use Read to inspect PNGs, model.part files, and review_bundle.json; "
                f"Write/Edit to write model.part and decision.json; Bash to copy files or run {partup_bin}.\n\n"
                + prompt_text
            )
            cmd = [
                str(claude_bin),
                "-p", full_prompt,
                "--model", model_id,
                *effort_args,
                "--permission-mode", "bypassPermissions",
                "--setting-sources", "",
                "--strict-mcp-config",
                "--mcp-config", str(tmp_work / "mcp_config.json"),
                "--output-format", "stream-json",
                "--verbose",
            ]
            filter_script = REPO_ROOT / "harness" / "stream_filter_claude.py"

        slot_desc = f"slot A={slot_map['A']}, slot B={slot_map['B']}" + (f", slot C={slot_map['C']}" if "C" in slot_map else "")
        print(f"[{fid}] blind review start ({reviewer_model}; {slot_desc})", flush=True)
        proc_rc = -1
        with open(stream_path, "wb") as fout, open(stderr_path, "wb") as ferr:
            try:
                proc = subprocess.run(cmd, cwd=tmp_work, env=env, input=stdin_bytes, stdout=fout, stderr=ferr, timeout=1800)
                proc_rc = proc.returncode
            except subprocess.TimeoutExpired:
                proc_rc = 124

        # Filter reviewer log cleanly
        subprocess.run(
            ["python3", str(filter_script), str(tmp_work)],
            stdin=open(stream_path, "rb"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if (tmp_work / "filtered.log").exists():
            shutil.copy2(tmp_work / "filtered.log", log_dir / f"{fid}.log")

        # Read decision & copy final artifacts
        decision = {"decision": "UNKNOWN", "reason": "", "flaws_a": [], "flaws_b": []}
        if (tmp_work / "decision.json").exists():
            try:
                decision = json.loads((tmp_work / "decision.json").read_text())
            except Exception as e:
                decision["parse_error"] = str(e)

        # Map anonymous decision back to actual source run
        dec_code = str(decision.get("decision", "UNKNOWN")).strip().upper()
        if dec_code == "PICK_A":
            chosen_source = slot_map["A"]
        elif dec_code == "PICK_B":
            chosen_source = slot_map["B"]
        elif dec_code == "PICK_C" and "C" in slot_map:
            chosen_source = slot_map["C"]
        elif dec_code == "FIX":
            chosen_source = "REVIEWER_FIX"
        else:
            chosen_source = "UNKNOWN"

        # Fallback if reviewer did not produce output.step: pick cleaner valid candidate (preferring cgb_valid != False)
        if not (tmp_work / "output.step").exists() or (tmp_work / "output.step").stat().st_size == 0:
            cands_info = bundle.get("candidates", {})
            scored_fbs: list[tuple[int, int, str, str, str]] = []
            for slot_letter, label in (("A", "cand_a"), ("B", "cand_b"), ("C", "cand_c")):
                if slot_letter not in slot_map:
                    continue
                ci = cands_info.get(label) or {}
                if not ci.get("present") or not (tmp_work / label / "output.step").exists():
                    continue
                inv_pen = 1 if ci.get("cgb_valid") is False else 0
                errs = int((ci.get("audit") or {}).get("error_count", 99))
                scored_fbs.append((inv_pen, errs, label, f"PICK_{slot_letter}", slot_map[slot_letter]))
            if scored_fbs:
                scored_fbs.sort(key=lambda t: (t[0], t[1]))
                _, best_err, fb, fb_dec, fb_src = scored_fbs[0]
                shutil.copy2(tmp_work / fb / "output.step", tmp_work / "output.step")
                for pfile in (tmp_work / fb).glob("*.part"):
                    shutil.copy2(pfile, tmp_work / pfile.name)
                dec_code = fb_dec
                chosen_source = fb_src
                decision["decision"] = dec_code
                decision["fallback"] = True
                decision["reason"] = f"Fallback to {fb} (audit errors={best_err}) after missing reviewer output."

        decision["slot_map"] = slot_map
        decision["chosen_source"] = chosen_source
        decision["reviewer_exit"] = proc_rc

        for fname in ("output.step", "model.part"):
            if (tmp_work / fname).exists():
                shutil.copy2(tmp_work / fname, res_dir / fname)
        (res_dir / "decision.json").write_text(json.dumps(decision, indent=2) + "\n")

        # Mirror work dir (without reference/)
        shutil.rmtree(tmp_work / "reference", ignore_errors=True)
        shutil.rmtree(tmp_work / "_scratch", ignore_errors=True)
        for p in tmp_work.iterdir():
            dst = real_work / p.name
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            if p.is_dir():
                shutil.copytree(p, dst)
            else:
                shutil.copy2(p, dst)

        out_ok = (res_dir / "output.step").exists() and (res_dir / "output.step").stat().st_size > 0
        print(
            f"[{fid}] DONE decision={dec_code} -> {chosen_source} "
            f"(output={'OK' if out_ok else 'MISSING'})",
            flush=True,
        )
        return {"fixture": fid, "ok": out_ok, **decision}
    finally:
        shutil.rmtree(tmp_work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("fixtures_file", type=Path)
    ap.add_argument("run_a", type=Path, help="First candidate results/<run> directory")
    ap.add_argument("run_b", type=Path, help="Second candidate results/<run> directory")
    ap.add_argument("out_run", help="Output run name under results/ and logs/")
    ap.add_argument("--reviewer-model", default="claude-opus-5-6:high")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--partup", type=Path, default=REPO_ROOT / ".partup/bin/partup")
    ap.add_argument("--resume", action="store_true", help="Skip fixtures that already have output.step + decision.json")
    ap.add_argument("--no-unanimous-fast-path", action="store_true", help="Always invoke reviewer LLM even when A and B are geometrically identical and clean")
    ap.add_argument("--no-lpt", action="store_true", help="Preserve fixture list order instead of Longest-Processing-Time-First scheduling")
    ap.add_argument("--list-disagreements", type=Path, default=None, help="Local-only scan (0 LLM tokens): write material A-vs-B disagreement fixture IDs to this file and exit")
    ap.add_argument("--tiebreak-run", type=Path, default=None, help="Optional sparse 3rd candidate results/<run> dir for 2-of-3 consensus tie-breaking on disagreement fixtures")
    ap.add_argument("--alternate-run", type=Path, default=None, help="Optional sparse results/<run> dir made with CGB_ALTERNATE_OF=<run_a>[,<run_b>]: the second reading of each agreed edit that has one")
    args = ap.parse_args()
    if args.alternate_run:
        err = validate_alternate_meta(args.alternate_run, args.run_a, args.run_b)
        if err:
            ap.error(err)

    fids = []
    for line in args.fixtures_file.read_text().splitlines():
        tok = line.split("#", 1)[0].strip()
        if tok.isdigit():
            fids.append(tok)
    if not fids:
        print("ERROR: no fixture IDs", file=sys.stderr)
        return 2

    partup_bin = args.partup.resolve()
    if args.list_disagreements is not None:
        return list_disagreements(fids, args.run_a, args.run_b, partup_bin, args.list_disagreements, jobs=args.jobs)

    # Snapshot git provenance BEFORE creating logs/<out_run>/ so clean runs stamp git_dirty=false truthfully
    git_commit = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()
    git_dirty = bool(subprocess.check_output(["git", "-C", str(REPO_ROOT), "status", "--porcelain"], text=True).strip())

    run_order = fids if args.no_lpt else order_fixtures_lpt(fids, args.run_a, args.run_b)
    unanimous_fast_path = not args.no_unanimous_fast_path

    out_dir = REPO_ROOT / "results" / args.out_run
    out_dir.mkdir(parents=True, exist_ok=True)

    is_codex = _is_codex_model(args.reviewer_model)
    is_agy = (not args.reviewer_model.startswith("claude-")) and (not is_codex)
    disabled_mcps: list[str] = []
    if is_agy:
        try:
            st = _get_agy_mcp_status()
            for name, enabled in st.items():
                if enabled:
                    _set_agy_mcp(name, False)
                    disabled_mcps.append(name)
            if disabled_mcps:
                print(f"[MCP] disabled for agy blind review: {disabled_mcps}", flush=True)
        except Exception as e:
            print(f"[MCP] warning: could not toggle agy MCPs: {e}", file=sys.stderr)

    summary = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            futs = [
                ex.submit(
                    review_one,
                    fid,
                    args.run_a,
                    args.run_b,
                    args.out_run,
                    args.reviewer_model,
                    partup_bin,
                    args.resume,
                    unanimous_fast_path,
                    args.tiebreak_run,
                    args.alternate_run,
                )
                for fid in run_order
            ]
            for fut in concurrent.futures.as_completed(futs):
                summary.append(fut.result())
    finally:
        for name in disabled_mcps:
            try:
                _set_agy_mcp(name, True)
            except Exception:
                pass
        if disabled_mcps:
            print(f"[MCP] restored: {disabled_mcps}", flush=True)

    summary.sort(key=lambda r: int(r["fixture"]))

    # Stamp truthful review provenance
    meta_a = json.loads((args.run_a / "run_meta.json").read_text()) if (args.run_a / "run_meta.json").exists() else {}
    meta_b = json.loads((args.run_b / "run_meta.json").read_text()) if (args.run_b / "run_meta.json").exists() else {}
    partup_meta_path = REPO_ROOT / ".partup" / "partup_meta.json"
    partup_meta = json.loads(partup_meta_path.read_text()) if partup_meta_path.exists() else {}

    if is_codex:
        rev_model_id = args.reviewer_model.split(":")[0]
        rev_eff = args.reviewer_model.split(":")[1] if ":" in args.reviewer_model else "model-default"
        rev_driver = "codex-cli"
        try:
            rev_driver_ver = subprocess.check_output([str(_find_codex()), "--version"], text=True).strip().splitlines()[0]
        except Exception:
            rev_driver_ver = "unknown"
    elif is_agy:
        rev_model_id, rev_eff = _parse_agy_model(args.reviewer_model)
        rev_driver = "agy"
        try:
            rev_driver_ver = subprocess.check_output([str(_find_agy()), "--version"], text=True).strip().splitlines()[0]
        except Exception:
            rev_driver_ver = "unknown"
    else:
        rev_model_id = args.reviewer_model.split(":")[0]
        rev_eff = args.reviewer_model.split(":")[1] if ":" in args.reviewer_model else "model-default"
        rev_driver = "claude-code"
        try:
            rev_driver_ver = subprocess.check_output([str(_find_claude()), "--version"], text=True).strip().splitlines()[0]
        except Exception:
            rev_driver_ver = "unknown"

    run_meta = {
        "run": args.out_run,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_family": "mixed" if any(int(f) < 200 for f in fids) and any(int(f) >= 200 for f in fids) else ("editing" if all(int(f) >= 200 for f in fids) else "generation"),
        "model": rev_model_id,
        "reasoning_effort": rev_eff or "model-default",
        "agent_driver": rev_driver,
        "driver_cli_version": rev_driver_ver,
        "agent_mode": "2-agent-blind-reviewer",
        "mcp_servers_disabled_during_review": disabled_mcps,
        "cad_stack": "partdown-partup",
        "partup_version": partup_meta.get("partup_version", meta_a.get("partup_version", "unknown")),
        "partup_git_commit": partup_meta.get("partup_git_commit", meta_a.get("partup_git_commit", "unknown")),
        "partup_binary_sha256": partup_meta.get("binary_sha256", meta_a.get("partup_binary_sha256", "unknown")),
        "candidate_partup_version": meta_a.get("partup_version", "unknown"),
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "fixture_list": str(args.fixtures_file),
        "fixtures": fids,
        "blind_review": {
            "candidate_run_a": {"run": args.run_a.name, "model": meta_a.get("model"), "effort": meta_a.get("reasoning_effort")},
            "candidate_run_b": {"run": args.run_b.name, "model": meta_b.get("model"), "effort": meta_b.get("reasoning_effort")},
            "reviewer_model": args.reviewer_model,
            "unanimous_fast_path": unanimous_fast_path,
            "lpt_scheduling": not args.no_lpt,
            **({"tiebreak_run": args.tiebreak_run.name} if args.tiebreak_run else {}),
            **({"alternate_run": args.alternate_run.name} if args.alternate_run else {}),
            "fast_path_count": sum(1 for r in summary if r.get("fast_path")),
            "decisions": {
                r["fixture"]: {
                    "decision": r.get("decision"),
                    "chosen_source": r.get("chosen_source"),
                    **({"fast_path": r["fast_path"]} if r.get("fast_path") else {}),
                }
                for r in summary
            },
        },
    }
    (out_dir / "run_meta.json").write_text(json.dumps(run_meta, indent=2) + "\n")
    (out_dir / "review_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\nBlind review complete -> {out_dir}")
    for r in summary:
        print(f"  [{r['fixture']}] {r.get('decision'):<6s} -> {r.get('chosen_source'):<28s} | {str(r.get('reason',''))[:110]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
