"""Unit tests for cgb-pd packaging and submission naming."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import package_submission as pkg


class PackagingTests(unittest.TestCase):
    def test_derive_submission_name(self) -> None:
        manifest = {
            "run_meta": {
                "model": "gemini-4-neon-high",
                "reasoning_effort": "high",
                "partup_version": "0.2.5",
            }
        }
        self.assertEqual(
            pkg.derive_submission_name(manifest),
            "partup-0.2.5-gemini-4-neon-high",
        )

    def test_derive_submission_name_claude(self) -> None:
        manifest = {
            "run_meta": {
                "model": "claude-opus-5-5-high",
                "reasoning_effort": "high",
                "partup_version": "0.2.5",
            }
        }
        self.assertEqual(
            pkg.derive_submission_name(manifest),
            "partup-0.2.5-opus-5.5-high",
        )

    def test_resolve_name_enforces_prefix(self) -> None:
        manifest = {
            "run_meta": {
                "model": "gemini-4-neon-high",
                "reasoning_effort": "high",
                "partup_version": "0.2.5",
            }
        }
        self.assertEqual(
            pkg.resolve_submission_name(manifest, "partup-0.2.5-gemini-4-neon-high-smoke3"),
            "partup-0.2.5-gemini-4-neon-high-smoke3",
        )
        with self.assertRaises(ValueError):
            pkg.resolve_submission_name(manifest, "my-custom-name")

    def test_build_submission_zip_pads_canonical_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "results" / "smoke"
            (root / "105").mkdir(parents=True)
            (root / "105" / "output.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n")
            manifest = {
                "run": "smoke",
                "run_meta": {
                    "model": "gemini-4-neon-high",
                    "reasoning_effort": "high",
                    "agy_cli_version": "1.6.4",
                    "agent_mode": "plan-then-accept-edits",
                    "partup_version": "0.2.5",
                    "partup_git_commit": "dae9654d35319ba62f8f62e07b41e0bd6c972444",
                    "git_commit": "abcdef1234567890",
                    "task_family": "generation",
                },
            }
            old_cwd = Path.cwd()
            try:
                import os

                os.chdir(tmp)
                full_set = Path(tmp) / "all.txt"
                full_set.write_text("101\n105\n201\n")
                zip_path = pkg.build_submission_zip(
                    root, manifest, str(full_set), "pzfreo", "partup-0.2.5-gemini-4-neon-high-test"
                )
                with zipfile.ZipFile(zip_path) as zf:
                    names = set(zf.namelist())
                    self.assertIn("meta.json", names)
                    self.assertIn("101/", names)
                    self.assertIn("105/", names)
                    self.assertIn("105/output.step", names)
                    self.assertIn("201/", names)
                    self.assertNotIn("101/output.step", names)
                    meta = json.loads(zf.read("meta.json"))
                    self.assertEqual(meta["submitter_name"], "pzfreo")
                    self.assertEqual(meta["submission_name"], "partup-0.2.5-gemini-4-neon-high-test")
                    self.assertTrue(meta["agree_to_publish"])
                    self.assertIn("PartUp 0.2.5", meta["notes"])
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
