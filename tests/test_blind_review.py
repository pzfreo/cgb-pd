"""Unit and integration tests for tools/blind_review.py optimizations."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import blind_review as br  # noqa: E402


class BlindReviewTests(unittest.TestCase):
    def test_compact_audit_tracks_fatal_and_new_fatal_codes(self) -> None:
        in_aud = br._compact_audit({
            "passed": False,
            "solid_valid": True,
            "solids": 1,
            "faces": 500,
            "warnings": [
                {"code": "fine_tessellation_failed", "severity": "error"},
                {"code": "edge_gap", "severity": "warning"},
            ],
            "errors": [],
        })
        self.assertEqual(in_aud["fatal_codes"], ["fine_tessellation_failed"])

        baseline = set(in_aud["fatal_codes"])
        # Same pre-existing warning -> zero new fatal codes
        same_cand = br._compact_audit({
            "passed": False,
            "solid_valid": True,
            "solids": 1,
            "faces": 502,
            "warnings": [{"code": "fine_tessellation_failed", "severity": "error"}],
            "errors": [],
        }, baseline_fatal_codes=baseline)
        self.assertEqual(same_cand["new_fatal_codes"], [])

        # Newly introduced mesh error -> surfaced in new_fatal_codes
        bad_cand = br._compact_audit({
            "passed": False,
            "solid_valid": True,
            "solids": 1,
            "faces": 502,
            "warnings": [
                {"code": "fine_tessellation_failed", "severity": "error"},
                {"code": "open_mesh_edges", "severity": "error"},
            ],
            "errors": [],
        }, baseline_fatal_codes=baseline)
        self.assertEqual(bad_cand["new_fatal_codes"], ["open_mesh_edges"])

    def test_unanimous_fast_pick_skips_generation_for_chirality_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sa = Path(tmp) / "a.step"
            sb = Path(tmp) / "b.step"
            sa.write_bytes(b"x" * 2000)
            sb.write_bytes(b"x" * 1000)
            bundle = {
                "task_type": "generation",
                "diff_a_vs_b": {"ok": True, "unchanged": True},
                "candidates": {
                    "cand_a": {
                        "present": True, "solids": 1, "faces": 40,
                        "bbox_min_mm": [0, 0, -5.0], "dimensions_mm": [50, 50, 10],
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": [], "warning_count": 1},
                    },
                    "cand_b": {
                        "present": True, "solids": 1, "faces": 40,
                        "bbox_min_mm": [0, 0, 0.0], "dimensions_mm": [50, 50, 10],
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": [], "warning_count": 0},
                    },
                },
            }
            # Generation tasks must NOT bypass the LLM reviewer (shared chirality flips require visual check)
            self.assertIsNone(br.check_unanimous_fast_pick(bundle, sa, sb))

    def test_unanimous_fast_pick_editing_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sa = Path(tmp) / "a.step"
            sb = Path(tmp) / "b.step"
            sa.write_bytes(b"x" * 100)
            sb.write_bytes(b"x" * 100)

            base_bundle = {
                "task_type": "editing",
                "diff_a_vs_b": {"ok": True, "unchanged": True},
                "candidates": {
                    "cand_a": {
                        "present": True, "solids": 1, "faces": 100,
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": ["fine_tessellation_failed"], "new_fatal_codes": [], "warning_count": 1},
                        "diff_from_input": {"ok": True, "unchanged": False},
                    },
                    "cand_b": {
                        "present": True, "solids": 1, "faces": 100,
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": ["fine_tessellation_failed"], "new_fatal_codes": [], "warning_count": 1},
                        "diff_from_input": {"same_as_cand_a": True},
                    },
                },
            }
            # Inherited input warning only + actual edit applied -> fast-pick succeeds
            self.assertIsNotNone(br.check_unanimous_fast_pick(base_bundle, sa, sb))

            # Inherited solid_valid=False from input.step (new_fatal_codes==[]) -> fast-pick succeeds
            inh_solid = json.loads(json.dumps(base_bundle))
            for k in ("cand_a", "cand_b"):
                inh_solid["candidates"][k]["audit"]["solid_valid"] = False
                inh_solid["candidates"][k]["audit"]["fatal_codes"] = ["fine_tessellation_failed", "solid_invalid"]
                inh_solid["candidates"][k]["audit"]["new_fatal_codes"] = []
            self.assertIsNotNone(br.check_unanimous_fast_pick(inh_solid, sa, sb))

            # Newly broken solid_valid=False (solid_invalid in new_fatal_codes) -> must NOT fast-pick
            new_solid = json.loads(json.dumps(inh_solid))
            new_solid["candidates"]["cand_a"]["audit"]["new_fatal_codes"] = ["solid_invalid"]
            self.assertIsNone(br.check_unanimous_fast_pick(new_solid, sa, sb))

            # Neither candidate actually edited input.step -> must NOT fast-pick
            no_edit = json.loads(json.dumps(base_bundle))
            no_edit["candidates"]["cand_a"]["diff_from_input"]["unchanged"] = True
            self.assertIsNone(br.check_unanimous_fast_pick(no_edit, sa, sb))

            # Newly introduced fatal defect -> must NOT fast-pick
            new_err = json.loads(json.dumps(base_bundle))
            new_err["candidates"]["cand_b"]["audit"]["new_fatal_codes"] = ["open_mesh_edges"]
            self.assertIsNone(br.check_unanimous_fast_pick(new_err, sa, sb))

            # Divergent A vs B -> must NOT fast-pick
            div = json.loads(json.dumps(base_bundle))
            div["diff_a_vs_b"]["unchanged"] = False
            self.assertIsNone(br.check_unanimous_fast_pick(div, sa, sb))

    def test_order_fixtures_lpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ra = Path(tmp) / "run_a"
            rb = Path(tmp) / "run_b"
            for fid, sz in [("101", 100), ("102", 500), ("201", 200), ("243", 5000)]:
                (ra / fid).mkdir(parents=True)
                (rb / fid).mkdir(parents=True)
                (ra / fid / "output.step").write_bytes(b"0" * sz)
                (rb / fid / "output.step").write_bytes(b"0" * sz)
            ordered = br.order_fixtures_lpt(["101", "102", "201", "243"], ra, rb)
            self.assertEqual(ordered, ["243", "201", "102", "101"])

    def test_compact_diff_bounds_analysis(self) -> None:
        big = {
            "ok": True,
            "unchanged": False,
            "delta_volume_mm3": 12.5,
            "analysis": [{"note": "x" * 300, "items": list(range(20))} for _ in range(15)],
        }
        c = br._compact_diff(big)
        self.assertEqual(len(c["analysis"]), 5)
        self.assertLessEqual(len(c["analysis"][0]["note"]), 160)
        self.assertEqual(len(c["analysis"][0]["items"]), 4)

    def test_classify_disagreement(self) -> None:
        ia = {"solids": 1, "volume_mm3": 10000.0, "dimensions_mm": [50.0, 40.0, 20.0], "topology": {"genus": 4}}
        ib = {"solids": 1, "volume_mm3": 10005.0, "dimensions_mm": [50.0, 40.0, 20.0], "topology": {"genus": 4}}
        # Unchanged diff -> not a disagreement
        self.assertEqual(br.classify_disagreement(ia, ib, {"ok": True, "unchanged": True}), (False, []))
        # Tiny diff (<1% vol, <0.5mm dim, same genus) -> not a material disagreement
        self.assertEqual(br.classify_disagreement(ia, ib, {"ok": True, "unchanged": False}), (False, []))
        # Genus mismatch -> material disagreement
        ib_g = {**ib, "topology": {"genus": 5}}
        dis, reasons = br.classify_disagreement(ia, ib_g, {"ok": True, "unchanged": False})
        self.assertTrue(dis)
        self.assertTrue(any("genus" in r for r in reasons))
        # Volume >1% mismatch -> material disagreement
        ib_v = {**ib, "volume_mm3": 10300.0}
        dis_v, reasons_v = br.classify_disagreement(ia, ib_v, {"ok": True, "unchanged": False})
        self.assertTrue(dis_v)
        self.assertTrue(any("vol(" in r for r in reasons_v))

    def test_validity_manifest_blocks_fast_pick_and_triggers_disagreement_and_rescue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sa = Path(tmp) / "a.step"
            sb = Path(tmp) / "b.step"
            sc = Path(tmp) / "c.step"
            for p in (sa, sb, sc):
                p.write_bytes(b"STEP")

            bundle = {
                "task_type": "editing",
                "diff_a_vs_b": {"ok": True, "unchanged": True},
                "candidates": {
                    "cand_a": {
                        "present": True, "solids": 1, "faces": 100, "cgb_valid": False,
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": [], "new_fatal_codes": []},
                        "diff_from_input": {"ok": True, "unchanged": False},
                    },
                    "cand_b": {
                        "present": True, "solids": 1, "faces": 100, "cgb_valid": False,
                        "audit": {"solid_valid": True, "error_count": 0, "fatal_codes": [], "new_fatal_codes": []},
                        "diff_from_input": {"same_as_cand_a": True},
                    },
                },
            }
            # Must NOT unanimous fast-pick when cgb_valid is False
            self.assertIsNone(br.check_unanimous_fast_pick(bundle, sa, sb))
            # Tiebreak candidate passing cgb_valid rescues when A & B both fail
            rescue = br.check_tiebreak_consensus(bundle, sc, sa, sb, Path("/bin/false"), Path(tmp), cgb_valid_c=True)
            self.assertIsNotNone(rescue)
            self.assertEqual(rescue[0], "PICK_C")
            # Invalid tiebreak candidate is ignored
            self.assertIsNone(
                br.check_tiebreak_consensus(bundle, sc, sa, sb, Path("/bin/false"), Path(tmp), cgb_valid_c=False)
            )

            # _load_validity_manifest parses package_submission.py manifest.json schema
            mrun = Path(tmp) / "run_x"
            mrun.mkdir()
            (mrun / "manifest.json").write_text(json.dumps({
                "fixtures": {
                    "240": {"proxy_status": "FAIL", "proxy_reasons": ["BREP not watertight"], "proxy_gate_engine": "cadgenbench"},
                    "101": {"proxy_status": "PASS", "proxy_reasons": [], "proxy_gate_engine": "cadgenbench"},
                }
            }))
            parsed = br._load_validity_manifest(mrun)
            self.assertFalse(parsed["240"]["valid"])
            self.assertTrue(parsed["101"]["valid"])
            self.assertEqual(parsed["240"]["reasons"], ["BREP not watertight"])

            # compute_tiebreak_consensus identifies 2-of-3 geometric agreement without skipping LLM review
            tb_bundle = {
                "task_type": "editing",
                "candidates": {
                    "cand_a": {
                        "present": True, "solids": 1, "volume_mm3": 49266107.0,
                        "dimensions_mm": [1005.2, 815.5, 220.0], "topology": {"genus": 12},
                        "audit": {"solid_valid": True, "error_count": 0, "new_fatal_codes": []},
                    },
                    "cand_b": {
                        "present": True, "solids": 1, "volume_mm3": 49909913.6,
                        "dimensions_mm": [1005.2, 815.5, 220.0], "topology": {"genus": 12},
                        "audit": {"solid_valid": True, "error_count": 0, "new_fatal_codes": []},
                    },
                    "cand_c": {
                        "present": True, "solids": 1, "volume_mm3": 49909913.6,
                        "dimensions_mm": [1005.2, 815.5, 220.0], "topology": {"genus": 12},
                        "audit": {"solid_valid": True, "error_count": 0, "new_fatal_codes": []},
                    },
                },
            }
            cons = br.compute_tiebreak_consensus(tb_bundle)
            self.assertIsNotNone(cons)
            self.assertEqual(cons["close_pairs"], ["B_and_C"])
            self.assertEqual(cons["majority_pair"], "B_and_C")
            # Does not blindly auto-pick via fast-path when A or B is clean
            self.assertIsNone(br.check_tiebreak_consensus(tb_bundle, sc, sa, sb, Path("/bin/false"), Path(tmp), cgb_valid_c=True))

    def test_session_precompute_live_if_available(self) -> None:
        partup = REPO_ROOT / ".partup/bin/partup"
        sa = REPO_ROOT / "results/full81-p0224-opus56-xhigh/101/output.step"
        sb = REPO_ROOT / "results/full81-p0224-gpt63-xhigh/101/output.step"
        if not (partup.is_file() and sa.is_file() and sb.is_file()):
            self.skipTest("local partup binary or fixture 101 outputs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            tw = Path(tmp)
            (tw / "cand_a").mkdir()
            (tw / "cand_b").mkdir()
            shutil.copy2(sa, tw / "cand_a/output.step")
            shutil.copy2(sb, tw / "cand_b/output.step")
            bundle = br._precompute_bundle_session("101", tw, is_edit=False, partup_bin=partup)
            self.assertTrue(bundle["candidates"]["cand_a"]["present"])
            self.assertTrue(bundle["candidates"]["cand_b"]["present"])
            self.assertTrue(bundle["diff_a_vs_b"]["unchanged"])
            for png in ("cand_a_sheet.png", "cand_a_bottom.png", "cand_a_lineart.png", "cand_b_sheet.png", "diff_a_vs_b.png"):
                self.assertTrue((tw / png).is_file() and (tw / png).stat().st_size > 0, f"missing {png}")
            # Generation task does not unanimous-fast-pick (always visual-reviews chirality)
            res = br.check_unanimous_fast_pick(bundle, tw / "cand_a/output.step", tw / "cand_b/output.step")
            self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main()
