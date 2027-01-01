"""Tests for the two readings of an edit, and that the prompts hold no benchmark answers."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "harness"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import blind_review as br  # noqa: E402
import readings  # noqa: E402

NARROW = {"summary": "Only the near lug grows.", "changes": "z 4 to 6", "stays": "the far lug"}
WIDE = {"summary": "Both lugs grow.", "changes": "z 4 to 6 on both", "stays": "the base"}
THIRD = {"summary": "The whole plate thickens.", "changes": "z 0 to -2", "stays": "the lugs"}


class ReadingsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name)

    def write(self, fid: str, data: object, run_dir: Path | None = None) -> None:
        target = (run_dir or self.run_dir) / fid
        target.mkdir(parents=True, exist_ok=True)
        (target / "readings.json").write_text(json.dumps(data))

    def test_alternate_is_the_reading_not_built(self) -> None:
        self.write("900", {"readings": [NARROW, WIDE], "built": 1})
        self.write("901", {"readings": [NARROW, WIDE], "built": 2})
        self.assertEqual(readings.alternate(self.run_dir, "900"), WIDE)
        self.assertEqual(readings.alternate(self.run_dir, "901"), NARROW)

    def test_no_alternate_without_a_usable_second_reading(self) -> None:
        self.write("900", {"readings": [NARROW], "built": 1})
        self.write("901", {"readings": [NARROW, NARROW], "built": 1})
        self.write("902", {"readings": [NARROW, WIDE], "built": 3})
        self.write("903", {"readings": [NARROW, {"summary": ""}], "built": 1})
        self.write("904", ["not", "an", "object"])
        self.write("905", {"readings": [NARROW, {**WIDE, "summary": NARROW["summary"]}], "built": 1})
        self.write("906", {"readings": [NARROW, WIDE], "built": True})
        for fid in ("900", "901", "902", "903", "904", "905", "906", "999"):
            self.assertIsNone(readings.alternate(self.run_dir, fid), fid)

    def test_pair_in_play_caps_to_two_readings_and_empty_spec_is_safe(self) -> None:
        self.write("910", {"readings": [NARROW, WIDE, THIRD], "built": 1})
        pair = readings.pair_in_play(self.run_dir, "910")
        self.assertEqual(pair, [NARROW, WIDE])
        spec = br.readings_spec(pair)
        self.assertIn(NARROW["summary"], spec)
        self.assertIn(WIDE["summary"], spec)
        self.assertNotIn(THIRD["summary"], spec)
        self.assertEqual(br.readings_spec([]), "")
        self.assertEqual(br.readings_spec([NARROW]), "")

    def test_pairwise_alternate_skips_disagreements_and_uses_run_b_fallback(self) -> None:
        run_a = self.run_dir / "run_a"
        run_b = self.run_dir / "run_b"
        # Fake partup binary reporting agreeing geometry on 201 & 202, diverging volume on 203
        fake_partup = self.run_dir / "fake_partup"
        fake_partup.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "p = sys.argv[2]\n"
            "vol = 1500.0 if ('run_b/203' in p) else 1000.0\n"
            "print(json.dumps({'solids': 1, 'volume_mm3': vol, 'dimensions_mm': [20.0, 20.0, 10.0], 'topology': {'genus': 1}}))\n"
        )
        fake_partup.chmod(0o755)

        for fid in ("201", "202", "203", "204"):
            for r in (run_a, run_b):
                (r / fid).mkdir(parents=True, exist_ok=True)
                (r / fid / "output.step").write_text("STEP")

        # 201: A & B agree, A listed 2 readings -> WIDE
        self.write("201", {"readings": [NARROW, WIDE], "built": 1}, run_a)
        self.write("201", {"readings": [NARROW], "built": 1}, run_b)
        # 202: A & B agree, A listed 1 reading while B listed 2 readings -> WIDE (from B!)
        self.write("202", {"readings": [NARROW], "built": 1}, run_a)
        self.write("202", {"readings": [NARROW, WIDE], "built": 1}, run_b)
        # 203: A & B already diverged (vol 1000 vs 1500) -> skipped!
        self.write("203", {"readings": [NARROW, WIDE], "built": 1}, run_a)
        self.write("203", {"readings": [WIDE, NARROW], "built": 1}, run_b)
        # 204: B failed validity manifest -> skipped (belongs to tiebreak rescue)
        self.write("204", {"readings": [NARROW, WIDE], "built": 1}, run_a)
        (run_b / "manifest.json").write_text(json.dumps({"fixtures": {"204": {"proxy_status": "FAIL"}}}))

        self.assertEqual(readings.alternate_for_runs([run_a, run_b], "201", fake_partup), WIDE)
        self.assertEqual(readings.alternate_for_runs([run_a, run_b], "202", fake_partup), WIDE)
        self.assertIsNone(readings.alternate_for_runs([run_a, run_b], "203", fake_partup))
        self.assertIsNone(readings.alternate_for_runs([run_a, run_b], "204", fake_partup))
        self.assertEqual(readings.pair_for_runs([run_a, run_b], "202"), [NARROW, WIDE])

    def test_prompt_asks_for_readings_or_gives_one(self) -> None:
        template = (REPO_ROOT / "harness" / "prompt_editing.txt").read_text()
        first = readings.edit_prompt(template, "Grow the {OUTPUT} lug.", "/w/output.step", "/b/partup", None)
        self.assertIn('"built": 1', first)
        self.assertIn("Grow the {OUTPUT} lug.", first)
        second = readings.edit_prompt(template, "Grow the lug.", "/w/output.step", "/b/partup", readings.as_text(WIDE))
        self.assertIn(WIDE["summary"], second)
        self.assertNotIn('"built": 1', second)
        for text in (first.replace("Grow the {OUTPUT} lug.", ""), second):
            self.assertIsNone(re.search(r"\{(EDIT|OUTPUT|PARTUP|READING|READINGS)\}", text))

    def test_alternate_rotates_through_every_slot(self) -> None:
        a, b, alt = Path("a"), Path("b"), Path("alt")
        seen = {
            slot for fid in ("900", "901", "902")
            for slot, run in br.assign_slots(fid, a, b, alt, True).items() if run == alt
        }
        self.assertEqual(seen, {"A", "B", "C"})
        # A tie-break, and a pair, are placed as before.
        self.assertEqual(br.assign_slots("901", a, b, alt, False), {"A": b, "B": a, "C": alt})
        self.assertEqual(br.assign_slots("900", a, b, None, False), {"A": a, "B": b})

    def test_reviewer_sees_readings_without_which_was_built(self) -> None:
        self.assertEqual(br.readings_spec([NARROW, WIDE]), br.readings_spec([WIDE, NARROW]))

    def test_unanimous_fast_pick_respects_distinct_cand_c_on_turn_zero(self) -> None:
        sa = self.run_dir / "a.step"
        sb = self.run_dir / "b.step"
        sa.write_text("STEP")
        sb.write_text("STEP")
        base_cand = {
            "present": True,
            "solids": 1,
            "faces": 20,
            "audit": {"solid_valid": True, "error_count": 0, "new_fatal_codes": [], "warning_count": 0},
            "diff_from_input": {"ok": True, "unchanged": False},
        }
        # On fid % 3 == 0, A and B are identical (run_a, run_b) while C is the alternate reading
        bundle_distinct_c = {
            "task_type": "editing",
            "diff_a_vs_b": {"ok": True, "unchanged": True},
            "diff_a_vs_c": {"ok": True, "unchanged": False},
            "candidates": {"cand_a": dict(base_cand), "cand_b": dict(base_cand), "cand_c": dict(base_cand)},
        }
        self.assertIsNone(br.check_unanimous_fast_pick(bundle_distinct_c, sa, sb))

        # When C also built the exact same clean geometry, fast-pick is safe (0 LLM tokens)
        bundle_all_same = {**bundle_distinct_c, "diff_a_vs_c": {"ok": True, "unchanged": True}}
        self.assertIsNotNone(br.check_unanimous_fast_pick(bundle_all_same, sa, sb))

    def test_tiebreak_and_alternate_coexist_and_validate_meta(self) -> None:
        ra = self.run_dir / "full-a"
        rb = self.run_dir / "full-b"
        alt = self.run_dir / "full-alt"
        tb = self.run_dir / "tie20"
        for d in (ra, rb, alt, tb):
            d.mkdir()
        (alt / "run_meta.json").write_text(json.dumps({"alternate_of": ["full-a", "full-b"]}))
        self.assertIsNone(br.validate_alternate_meta(alt, ra, rb))
        self.assertIsNone(br.validate_alternate_meta(alt, rb, ra))
        (alt / "run_meta.json").write_text(json.dumps({"alternate_of": "full-a"}))
        self.assertIsNone(br.validate_alternate_meta(alt, ra, rb))
        self.assertIsNotNone(br.validate_alternate_meta(alt, rb, ra))

        # Disjoint routing: 204 has alternate only; 115 has tiebreak only; 207 has both -> tiebreak wins
        for d, fid in ((alt, "204"), (tb, "115"), (alt, "207"), (tb, "207")):
            (d / fid).mkdir(parents=True, exist_ok=True)
            (d / fid / "output.step").write_text("STEP")
        self.assertEqual(br.select_third_run("204", ra, rb, tb, alt), (alt, True))
        self.assertEqual(br.select_third_run("115", ra, rb, tb, alt), (tb, False))
        self.assertEqual(br.select_third_run("207", ra, rb, tb, alt), (tb, False))
        self.assertEqual(br.select_third_run("210", ra, rb, tb, alt), (None, False))

    def test_reviewer_prompt_allows_pick_c_when_a_and_b_agree(self) -> None:
        reviewer_prompt = (REPO_ROOT / "harness" / "prompt_reviewer.txt").read_text()
        self.assertNotIn("ALWAYS pick `PICK_A` or `PICK_B`", reviewer_prompt)
        self.assertIn("PICK_C", reviewer_prompt)

    def test_zero_alternate_sweep_writes_run_meta_for_blind_review(self) -> None:
        # Simulate run_sweep.sh with CGB_ALTERNATE_OF pointing at a run that has 0 second readings
        sandbox_repo = self.run_dir / "repo"
        (sandbox_repo / "harness").mkdir(parents=True)
        (sandbox_repo / "results" / "base-a" / "201").mkdir(parents=True)
        (sandbox_repo / "results" / "base-b" / "201").mkdir(parents=True)
        (sandbox_repo / "results" / "base-a" / "201" / "readings.json").write_text(
            json.dumps({"readings": [NARROW], "built": 1})
        )
        for rel in ("run_sweep.sh", "harness/readings.py"):
            dst = sandbox_repo / rel
            dst.write_text((REPO_ROOT / rel).read_text())
            dst.chmod(0o755)
        fake_bin = self.run_dir / "bin"
        fake_bin.mkdir()
        for tool, body in (
            ("partup", "#!/bin/sh\necho 'partup 0.2.30'\n"),
            ("codex", "#!/bin/sh\necho 'codex 0.1'\n"),
            ("uv", "#!/bin/sh\nexit 0\n"),
        ):
            p = fake_bin / tool
            p.write_text(body)
            p.chmod(0o755)
        splits = sandbox_repo / "list.txt"
        splits.write_text("201\n")
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "CGB_ALTERNATE_OF": "base-a,base-b"}
        res = subprocess.run(
            ["bash", str(sandbox_repo / "run_sweep.sh"), str(splits), "empty-alt", "gpt-6.3-sol:high", "1", str(fake_bin / "partup")],
            cwd=sandbox_repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        meta = json.loads((sandbox_repo / "results" / "empty-alt" / "run_meta.json").read_text())
        self.assertEqual(meta["alternate_of"], ["base-a", "base-b"])
        self.assertEqual(meta["fixtures"], [])
        self.assertIsNone(
            br.validate_alternate_meta(
                sandbox_repo / "results" / "empty-alt",
                sandbox_repo / "results" / "base-a",
                sandbox_repo / "results" / "base-b",
            )
        )

    def test_alternate_rejected_removes_baseline_step_and_part(self) -> None:
        sandbox_repo = self.run_dir / "repo_rej"
        (sandbox_repo / "harness").mkdir(parents=True)
        (sandbox_repo / "results" / "base-a" / "201").mkdir(parents=True)
        (sandbox_repo / "results" / "base-a" / "201" / "readings.json").write_text(
            json.dumps({"readings": [NARROW, WIDE], "built": 1})
        )
        (sandbox_repo / ".fixture_cache" / "201").mkdir(parents=True)
        (sandbox_repo / ".fixture_cache" / "201" / "edit_description.txt").write_text("Grow the lug.\n")
        for rel in ("run_sweep.sh", "harness/readings.py"):
            dst = sandbox_repo / rel
            dst.write_text((REPO_ROOT / rel).read_text())
            dst.chmod(0o755)
        # Stub codex driver that banks baseline model.part + output.step, then rejects the reading
        drv = sandbox_repo / "harness" / "run_fixture_codex.sh"
        drv.write_text(
            "#!/usr/bin/env bash\n"
            "mkdir -p \"$2\"\n"
            "echo 'baseline' > \"$2/model.part\"\n"
            "echo 'STEP' > \"$2/output.step\"\n"
            "echo 'contradicts request' > \"$2/alternate_rejected.txt\"\n"
        )
        drv.chmod(0o755)
        fake_partup = self.run_dir / "partup_stub"
        fake_partup.write_text("#!/bin/sh\necho 'partup 0.2.30'\n")
        fake_partup.chmod(0o755)
        env = {**os.environ, "CGB_ALTERNATE_OF": "base-a"}
        res = subprocess.run(
            ["bash", str(sandbox_repo / "run_sweep.sh"), "--one", "201", "alt-run", "gpt-6.3-sol:high", str(fake_partup)],
            cwd=sandbox_repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res_201 = sandbox_repo / "results" / "alt-run" / "201"
        self.assertTrue((res_201 / "alternate_rejected.txt").is_file())
        self.assertFalse((res_201 / "output.step").exists())
        self.assertFalse((res_201 / "model.part").exists())


class PromptsHoldNoAnswersTests(unittest.TestCase):
    """The prompts must not repeat a benchmark request. Set CGB_INPUTS, or have .fixture_cache/."""

    def test_prompts_share_no_values_or_phrases_with_requests(self) -> None:
        inputs = Path(os.environ.get("CGB_INPUTS") or REPO_ROOT / ".fixture_cache")
        requests = {p.parent.name: p.read_text() for p in inputs.glob("2*/edit_description.txt")}
        if not requests:
            self.skipTest("no fetched edit requests")
        change = re.compile(r"(\d+(?:\.\d+)?)\s*mm\b[^.\d]{0,40}?\bto\s+(\d+(?:\.\d+)?)\s*mm")
        targets = sorted((REPO_ROOT / "harness").glob("prompt_*.txt")) + sorted(
            (REPO_ROOT / "harness").glob("run_fixture_*.sh")
        )
        for prompt in targets:
            text = prompt.read_text()
            values = set(change.findall(text))
            phrases = self.phrases(text)
            for fid, request in requests.items():
                self.assertFalse(values & set(change.findall(request)), f"{prompt.name} has the values of {fid}")
                self.assertFalse(phrases & self.phrases(request), f"{prompt.name} has a phrase of {fid}")

    @staticmethod
    def phrases(text: str, n: int = 5) -> set[tuple[str, ...]]:
        words = re.findall(r"[a-z0-9]+", text.lower())
        return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


if __name__ == "__main__":
    unittest.main()
