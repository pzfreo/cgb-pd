#!/usr/bin/env python3
"""Two readings of one edit request.

An editing run writes `readings.json` before it edits: the ways the request could fairly be
read, and which one it built. A second sweep (`CGB_ALTERNATE_OF=<run>`) builds the other one.

  readings.py list RUN_DIR FIXTURE...        fixtures of RUN_DIR that have an unbuilt reading
  readings.py alternate RUN_DIR FIXTURE      that reading, as text
  readings.py prompt TEMPLATE EDIT OUT PARTUP  the editing prompt (stdout)

`prompt` asks for `readings.json`, or for the reading in the file CGB_ALTERNATE_READING names.
Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIELDS = ("summary", "changes", "stays")


def load(run_dir: Path, fid: str) -> tuple[list[dict[str, str]], int]:
    """The readings of *fid* in *run_dir* and the index of the one it built; ([], 0) if unusable."""
    try:
        data = json.loads((run_dir / fid / "readings.json").read_text())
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
    """The first reading of *fid* that *run_dir* did not build."""
    readings, built = load(run_dir, fid)
    rest = [r for i, r in enumerate(readings) if i != built and r != readings[built]]
    return rest[0] if rest else None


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


def main(argv: list[str]) -> int:
    command, *args = argv
    if command == "list":
        run_dir, *fids = args
        print("\n".join(f for f in fids if alternate(Path(run_dir), f)))
    elif command == "alternate":
        reading = alternate(Path(args[0]), args[1])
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
