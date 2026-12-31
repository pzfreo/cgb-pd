"""Tests for the two readings of an edit, and that the prompts hold no benchmark answers."""

import json
import os
import re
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


class ReadingsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name)

    def write(self, fid: str, data: object) -> None:
        (self.run_dir / fid).mkdir()
        (self.run_dir / fid / "readings.json").write_text(json.dumps(data))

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
        for fid in ("900", "901", "902", "903", "904", "999"):
            self.assertIsNone(readings.alternate(self.run_dir, fid), fid)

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


class PromptsHoldNoAnswersTests(unittest.TestCase):
    """The prompts must not repeat a benchmark request. Set CGB_INPUTS, or have .fixture_cache/."""

    def test_prompts_share_no_values_or_phrases_with_requests(self) -> None:
        inputs = Path(os.environ.get("CGB_INPUTS") or REPO_ROOT / ".fixture_cache")
        requests = {p.parent.name: p.read_text() for p in inputs.glob("2*/edit_description.txt")}
        if not requests:
            self.skipTest("no fetched edit requests")
        change = re.compile(r"(\d+(?:\.\d+)?)\s*mm\b[^.\d]{0,40}?\bto\s+(\d+(?:\.\d+)?)\s*mm")
        for prompt in sorted((REPO_ROOT / "harness").glob("prompt_*.txt")):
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
