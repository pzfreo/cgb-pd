#!/usr/bin/env python3
"""Two readings of one edit request.

An editing run writes `readings.json` before it edits: the ways the request could fairly be
read, and which one it built. A second sweep (`CGB_ALTERNATE_OF=<run>[,<run_b>]`) builds the
other one for edits that still need it.

  readings.py list [--partup BIN] RUN_DIR[,RUN_B] FIXTURE...  fixtures with an unbuilt reading
  readings.py alternate RUN_DIR[,RUN_B] FIXTURE               that reading, as text
  readings.py prompt TEMPLATE EDIT OUT PARTUP                 the editing prompt (stdout)

`prompt` asks for `readings.json`, or for the reading in the file CGB_ALTERNATE_READING names.
Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIELDS = ("summary", "changes", "stays")


def load(run_dir: Path, fid: str) -> tuple[list[dict[str, str]], int]:
    """The readings of *fid* in *run_dir* and the index of the one it built; ([], 0) if unusable."""
    try:
        data = json.loads((run_dir / fid / "readings.json").read_text())
        if not isinstance(data, dict) or isinstance(data.get("built"), bool):
            return [], 0
        readings = [
            {k: str(r.get(k) or "").strip() for k in FIELDS}
            for r in data["readings"]
        ]
        built = int(data.get("built", 1)) - 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [], 0
    if not readings or not all(r["summary"] for r in readings) or not 0 <= built < len(readings):
        return [], 0
    return readings, built


def alternate(run_dir: Path, fid: str) -> dict[str, str] | None:
    """The first reading of *fid* that *run_dir* did not build (with a distinct summary)."""
    readings, built = load(run_dir, fid)
    rest = [
        r
        for i, r in enumerate(readings)
        if i != built and r != readings[built] and r["summary"] != readings[built]["summary"]
    ]
    return rest[0] if rest else None


def pair_in_play(run_dir: Path, fid: str) -> list[dict[str, str]]:
    """The built reading and first alternate reading of *fid* in *run_dir* ([] if none)."""
    readings, built = load(run_dir, fid)
    alt = alternate(run_dir, fid)
    return [readings[built], alt] if readings and alt is not None else []


def _manifest_invalid(run_dir: Path, fid: str) -> bool:
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        return False
    try:
        entry = (json.loads(mpath.read_text()).get("fixtures") or {}).get(str(fid)) or {}
    except (OSError, ValueError, AttributeError):
        return False
    return entry.get("proxy_status") in ("FAIL", "ERROR")


def _runs_agree(
    run_a: Path,
    run_b: Path,
    fid: str,
    partup_bin: Path | None = None,
    *,
    vol_pct_thresh: float = 1.0,
    bbox_mm_thresh: float = 0.5,
) -> bool:
    """True when *run_a* and *run_b* both produced valid, materially agreeing solids on *fid*."""
    pa = run_a / fid / "output.step"
    pb = run_b / fid / "output.step"
    if not (pa.is_file() and pb.is_file() and pa.stat().st_size > 0 and pb.stat().st_size > 0):
        return False
    if _manifest_invalid(run_a, fid) or _manifest_invalid(run_b, fid):
        return False
    if partup_bin is None or not partup_bin.is_file():
        return True
    try:
        ia = json.loads(
            subprocess.check_output(
                [str(partup_bin), "info", str(pa), "--json", "--compact"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        )
        ib = json.loads(
            subprocess.check_output(
                [str(partup_bin), "info", str(pb), "--json", "--compact"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    sol_a, sol_b = ia.get("solids"), ib.get("solids")
    if sol_a != sol_b or (sol_a or 0) != 1:
        return False
    gen_a = (ia.get("topology") or {}).get("genus")
    gen_b = (ib.get("topology") or {}).get("genus")
    if gen_a is not None and gen_b is not None and gen_a != gen_b:
        return False
    va = float(ia.get("volume_mm3") or 0.0)
    vb = float(ib.get("volume_mm3") or 0.0)
    if max(va, vb) > 0 and abs(vb - va) / max(va, vb) * 100.0 > vol_pct_thresh:
        return False
    da, db = ia.get("dimensions_mm"), ib.get("dimensions_mm")
    if isinstance(da, list) and isinstance(db, list) and len(da) == 3 and len(db) == 3:
        if max(abs(x - y) for x, y in zip(sorted(da), sorted(db))) > bbox_mm_thresh:
            return False
    return True


def alternate_for_runs(
    runs: list[Path],
    fid: str,
    partup_bin: Path | None = None,
    *,
    require_agreement: bool = True,
) -> dict[str, str] | None:
    """Unbuilt reading for *fid* across one run or an agreeing (run_a, run_b) pair."""
    if not runs:
        return None
    if len(runs) >= 2 and require_agreement and not _runs_agree(runs[0], runs[1], fid, partup_bin):
        return None
    for rdir in runs:
        alt = alternate(rdir, fid)
        if alt is not None:
            return alt
    return None


def pair_for_runs(runs: list[Path], fid: str) -> list[dict[str, str]]:
    """The two readings in play for *fid* from the first run in *runs* that recorded two."""
    for rdir in runs:
        pair = pair_in_play(rdir, fid)
        if pair:
            return pair
    return []


def as_text(reading: dict[str, str]) -> str:
    lines = [reading["summary"]]
    if reading["changes"]:
        lines.append(f"Changes: {reading['changes']}")
    if reading["stays"]:
        lines.append(f"Stays as it is: {reading['stays']}")
    return "\n".join(lines)


def edit_prompt(template: str, edit: str, out: str, partup: str, reading: str | None) -> str:
    """*template* filled in. Each value goes in once, so braces in one are never read as a field."""
    section = HERE / ("prompt_editing_alternate.txt" if reading else "prompt_editing_readings.txt")
    template = template.replace("{READINGS}", section.read_text().strip())
    values = {"EDIT": edit, "OUTPUT": out, "PARTUP": partup, "READING": reading or ""}
    return re.sub(r"\{(EDIT|OUTPUT|PARTUP|READING)\}", lambda m: values[m[1]], template)


def _split_runs(spec: str) -> list[Path]:
    return [Path(p) for p in spec.split(",") if p.strip()]


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    command, *args = argv
    if command == "list":
        partup_bin: Path | None = None
        if len(args) >= 2 and args[0] == "--partup":
            partup_bin = Path(args[1])
            args = args[2:]
        run_spec, *fids = args
        runs = _split_runs(run_spec)
        matched = [f for f in fids if alternate_for_runs(runs, f, partup_bin) is not None]
        if matched:
            print("\n".join(matched))
    elif command == "alternate":
        runs = _split_runs(args[0])
        reading = alternate_for_runs(runs, args[1], require_agreement=False)
        if reading is None:
            return 1
        print(as_text(reading))
    elif command == "prompt":
        template, edit, out, partup = args
        source = os.environ.get("CGB_ALTERNATE_READING")
        sys.stdout.write(edit_prompt(
            Path(template).read_text(), Path(edit).read_text().strip(), out, partup,
            Path(source).read_text().strip() if source else None,
        ))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
