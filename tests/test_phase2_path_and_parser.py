"""Phase-2 regressions: path policy, archive limits, degradation and outline gate."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path
import tempfile
import unittest

from layout_polish.optimizers.geometry2d import stitch_segments_to_polygons
from layout_polish.parser.degradation import DegradationReport
from layout_polish.parser.eprj3_loader import load_pcb_file
from layout_polish.parser.epro2_unpacker import unpack_epro2_with_manifest
from layout_polish.path_policy import (
    ArchiveLimits,
    PathPolicyError,
    child_path,
    inspect_archive,
    validate_relative_parts,
)
from layout_polish.services import _open_outline_refusal


class PathPolicyTests(unittest.TestCase):
    def test_relative_names_reject_traversal_absolute_and_device_names(self) -> None:
        for bad in (
            "../evil.txt",
            "a/../../evil.txt",
            "a\\..\\evil.txt",
            "/abs/file.txt",
            "C:/abs/file.txt",
            "CON.txt",
            "folder/nul",
            "trailing.",
            "trailing ",
            "bad:name.txt",
        ):
            with self.subTest(name=bad):
                with self.assertRaises(PathPolicyError):
                    validate_relative_parts(bad)

    def test_child_path_stays_inside_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            root.mkdir()
            target = child_path(root, "sub/file.txt")
            self.assertTrue(str(target).startswith(str(root.resolve())))
            with self.assertRaises(PathPolicyError):
                child_path(root, "../outside.txt")

    def test_child_path_rejects_symlink_components(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            root.mkdir()
            outside = Path(td) / "outside"
            outside.mkdir()
            link = root / "link"
            try:
                os.symlink(outside, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation unavailable on this host")
            with self.assertRaises(PathPolicyError):
                child_path(root, "link/evil.txt")


class ArchivePolicyTests(unittest.TestCase):
    def _zip(self, path: Path, entries: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries.items():
                zf.writestr(name, data)

    def test_archive_rejects_traversal_duplicate_and_ratio_bomb(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.zip"
            self._zip(bad, {"ok.txt": b"x", "../evil.txt": b"x"})
            with zipfile.ZipFile(bad) as zf:
                with self.assertRaises(PathPolicyError):
                    inspect_archive(zf)

            dup = Path(td) / "dup.zip"
            self._zip(dup, {"A.txt": b"1", "a.txt": b"2"})
            with zipfile.ZipFile(dup) as zf:
                with self.assertRaises(PathPolicyError):
                    inspect_archive(zf)

            bad_dir = Path(td) / "baddir.zip"
            self._zip(bad_dir, {"../evil/": b"", "ok.txt": b"x"})
            with zipfile.ZipFile(bad_dir) as zf:
                with self.assertRaises(PathPolicyError):
                    inspect_archive(zf)

            bomb = Path(td) / "bomb.zip"
            self._zip(bomb, {"big.bin": b"\0" * (512 * 1024)})
            with zipfile.ZipFile(bomb) as zf:
                with self.assertRaises(PathPolicyError):
                    inspect_archive(
                        zf,
                        ArchiveLimits(
                            max_single_bytes=1024 * 1024,
                            max_total_bytes=1024 * 1024,
                            max_compression_ratio=10.0,
                        ),
                    )

    def test_unpacker_rejects_traversal_member_and_invalid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            traversal = Path(td) / "traversal.epro2"
            self._zip(traversal, {"project.epru": b"", "../evil.txt": b"x"})
            with self.assertRaises(PathPolicyError):
                unpack_epro2_with_manifest(traversal, Path(td) / "out")

            broken = Path(td) / "broken.epro2"
            self._zip(broken, {"project.epru": b"\xff\xfe\x00"})
            with self.assertRaises(ValueError):
                unpack_epro2_with_manifest(broken, Path(td) / "out2")

    def test_examples_extract_rejects_unsafe_directory_and_symlink(self) -> None:
        from layout_polish.examples_fetch import ExampleFetchError, _extract

        with tempfile.TemporaryDirectory() as td:
            bad_dir = Path(td) / "baddir.zip"
            self._zip(
                bad_dir,
                {"repo-demo/../evil/": b"", "repo-demo/readme.md": b"ok"},
            )
            with self.assertRaises(ExampleFetchError) as ctx:
                _extract(bad_dir, {"exclude": ["*"]}, Path(td) / "stage1")
            self.assertEqual(ctx.exception.code, "unsafe_archive")

            link = Path(td) / "link.zip"
            with zipfile.ZipFile(link, "w") as zf:
                info = zipfile.ZipInfo("repo-demo/escape")
                info.external_attr = 0o120777 << 16
                zf.writestr(info, b"/etc/passwd")
            with self.assertRaises(ExampleFetchError) as ctx:
                _extract(link, {"exclude": ["*"]}, Path(td) / "stage2")
            self.assertEqual(ctx.exception.code, "unsafe_archive")

    def test_unpack_manifest_always_carries_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "clean.epro2"
            self._zip(
                archive,
                {
                    "project.epru": (
                        b'{"type":"DOCHEAD","ticket":1}||'
                        b'{"docType":"PCB","uuid":"p1"}|\n'
                    )
                },
            )
            _manifest, manifest = unpack_epro2_with_manifest(
                archive, Path(td) / "out"
            )
            self.assertIn("degradation", manifest)
            self.assertFalse(manifest["degradation"]["degraded"])


class OutlineAndDegradationTests(unittest.TestCase):
    def test_kicad_report_maps_to_unified_degradation(self) -> None:
        from layout_polish.parser.kicad_pcb import KicadParseReport

        report = KicadParseReport(
            source_name="x.kicad_pcb",
            skipped={"arc_track_not_converted": 2},
            unparsed_top_level={"gr_rect": 1},
            warnings=["sample warning"],
        )
        deg = report.degradation_report()
        codes = {item.code: item for item in deg.items}
        self.assertEqual(codes["KICAD_ARC_TRACK_NOT_CONVERTED"].count, 2)
        self.assertEqual(codes["KICAD_ARC_TRACK_NOT_CONVERTED"].severity, "warning")
        self.assertEqual(codes["KICAD_UNPARSED_TOP_LEVEL:GR_RECT"].severity, "info")
        self.assertTrue(deg.degraded)

    def test_open_outline_is_reported_and_refused(self) -> None:
        lines = [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"p1"}|',
            '{"type":"LINE","ticket":2,"id":"l1"}||{"layerId":11,"netName":"","startX":0,"startY":0,"endX":100,"endY":0,"width":10}|',
            '{"type":"LINE","ticket":3,"id":"l2"}||{"layerId":11,"netName":"","startX":100,"startY":0,"endX":100,"endY":100,"width":10}|',
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "open.epcb2"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            pcb = load_pcb_file(path)
        self.assertEqual(pcb.board_outline_status, "open")
        codes = {item.code for item in pcb.degradation.items}
        self.assertIn("BOARD_OUTLINE_OPEN", codes)
        refusal = _open_outline_refusal("proj", [pcb], dry_run=False)
        self.assertIsNotNone(refusal)
        assert refusal is not None
        self.assertEqual(refusal["status"], "BLOCKED")
        self.assertEqual(refusal["error_code"], "BOARD_OUTLINE_OPEN")
        self.assertFalse(refusal["ok"])

    def test_stitcher_exposes_open_chains(self) -> None:
        open_chains: list[list[tuple[float, float]]] = []
        loops = stitch_segments_to_polygons(
            [
                [(0.0, 0.0), (10.0, 0.0)],
                [(10.0, 0.0), (10.0, 10.0)],
            ],
            open_out=open_chains,
        )
        self.assertEqual(loops, [])
        self.assertEqual(len(open_chains), 1)
        self.assertEqual(len(open_chains[0]), 3)

    def test_malformed_log_lines_are_reported_not_silently_dropped(self) -> None:
        lines = [
            '{"type":"LINE","ticket":1,"id":"early"}||{"layerId":11}|',
            'this is not a log line',
            '{"type":"DOCHEAD","ticket":2}||{"docType":"PCB","uuid":"p1"}|',
            '{"type":"LINE","ticket":3,"id":"l1"}||{bad json|',
            '{"type":"LINE","ticket":4,"id":"l2"}||{"layerId":11,"startX":0,"startY":0,"endX":10,"endY":0,"width":1}|',
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lossy.epcb2"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            pcb = load_pcb_file(path)
        codes = {item.code for item in pcb.degradation.items}
        self.assertIn("NON_STANDARD_LOG_LINE", codes)
        self.assertIn("RECORD_BEFORE_DOCHEAD", codes)
        self.assertIn("MALFORMED_LOG_RECORD", codes)
        self.assertEqual(pcb.board_outline_status, "open")

    def test_degradation_report_merges_counts(self) -> None:
        report = DegradationReport()
        report.add("X", "msg", severity="warning", source="a")
        report.add("X", "msg", severity="warning", source="a")
        data = report.to_dict()
        self.assertTrue(data["degraded"])
        self.assertEqual(data["items"][0]["count"], 2)


if __name__ == "__main__":
    unittest.main()
