"""Opt-in downloadable example boards: manifest, fetch safety, CLI.

No network: fetch happy-path uses a local fixture archive via the
injectable opener.  Third-party design files are never committed.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.examples_fetch import (  # noqa: E402
    ExampleFetchError,
    fetch_example,
    list_examples,
    load_manifest,
)


def _fixture_manifest(archive: bytes, **overrides) -> dict:
    entry = {
        "slug": "fixture-board",
        "name": "Fixture Board",
        "layers": 4,
        "license": "MIT",
        "attribution": "Fixture Author",
        "source_url": "https://example.invalid/fixture",
        "pinned_commit": "0" * 40,
        "archive_url": "https://example.invalid/fixture.zip",
        "archive_sha256": hashlib.sha256(archive).hexdigest(),
        "archive_bytes": len(archive),
        "extracted_bytes": 0,
        "default_download": False,
        "status": "fixture",
        "engine_parse": "ok",
        "engine_headline": "fixture",
        "include": ["LICENSE", "hardware/"],
        "exclude": ["hardware/output/"],
        "notes": "fixture",
    }
    entry.update(overrides)
    # Pad to a valid 6-board manifest (4/4/6/6/8/8) around the fixture.
    others = []
    for i, layers in enumerate([4, 6, 6, 8, 8]):
        other = dict(entry)
        other["slug"] = f"fixture-other-{i}"
        other["layers"] = layers
        others.append(other)
    return {"schema_version": 1, "bundled": [], "downloadable": [entry, *others]}


def _make_archive(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestManifest(unittest.TestCase):
    def test_real_manifest_shape(self) -> None:
        manifest = load_manifest()
        downloadable = manifest["downloadable"]
        self.assertEqual(len(downloadable), 6)
        self.assertEqual(sorted(e["layers"] for e in downloadable), [4, 4, 6, 6, 8, 8])
        self.assertTrue(all(e["default_download"] is False for e in downloadable))
        self.assertEqual(len(manifest["bundled"]), 3)
        slugs = {e["slug"] for e in downloadable}
        self.assertEqual(
            slugs,
            {"minif405-hd", "glasgow-revc3", "antmicro-sodimm",
             "ss-handheld", "zynqpcb", "jetson-nano-baseboard"},
        )
        # SS Handheld must never extract the GPL rtl/ tree.
        ss = next(e for e in downloadable if e["slug"] == "ss-handheld")
        self.assertFalse(any(p.startswith("rtl") for p in ss["include"]))
        # zynqPCB parse failure is honestly labeled, not hidden.
        zynq = next(e for e in downloadable if e["slug"] == "zynqpcb")
        self.assertEqual(zynq["engine_parse"], "failed")

    def test_list_status_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = list_examples(cache_dir=tmp)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["bundled"]), 3)
        self.assertTrue(
            all(e["status"] == "not_downloaded" for e in result["downloadable"]))


class TestFetch(unittest.TestCase):
    def _archive(self) -> bytes:
        return _make_archive({
            "repo-abc/LICENSE": b"MIT",
            "repo-abc/hardware/board.kicad_pcb": b"(kicad_pcb)",
            "repo-abc/hardware/output/render.png": b"png",
            "repo-abc/rtl/secret.v": b"gpl",
            "repo-abc/README.md": b"hi",
        })

    def test_fetch_happy_path_subtree_exclusion(self) -> None:
        archive = self._archive()
        manifest = _fixture_manifest(archive)
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_example(
                "fixture-board", cache_dir=tmp, manifest=manifest,
                opener=lambda url: io.BytesIO(archive))
            board = Path(tmp) / "fixture-board"
            self.assertEqual(result["status"], "downloaded")
            self.assertTrue((board / "LICENSE").is_file())
            self.assertTrue((board / "hardware/board.kicad_pcb").is_file())
            self.assertFalse((board / "hardware/output").exists())
            self.assertFalse((board / "rtl").exists())
            self.assertFalse((board / "README.md").exists())
            state = json.loads(
                (board / ".layoutpolish-example.json").read_text(encoding="utf-8"))
            self.assertEqual(state["pinned_commit"], "0" * 40)
            # Second fetch without force: no network, already_downloaded.
            def boom(url):  # pragma: no cover - must not be called
                raise AssertionError("network touched on already_downloaded")
            again = fetch_example(
                "fixture-board", cache_dir=tmp, manifest=manifest, opener=boom)
            self.assertEqual(again["status"], "already_downloaded")

    def test_hash_mismatch_refuses_and_installs_nothing(self) -> None:
        archive = self._archive()
        manifest = _fixture_manifest(archive, archive_sha256="f" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExampleFetchError) as ctx:
                fetch_example(
                    "fixture-board", cache_dir=tmp, manifest=manifest,
                    opener=lambda url: io.BytesIO(archive))
            self.assertEqual(ctx.exception.code, "hash_mismatch")
            self.assertFalse((Path(tmp) / "fixture-board").exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_zip_slip_refused(self) -> None:
        archive = _make_archive({
            "repo-abc/LICENSE": b"MIT",
            "repo-abc/hardware/../../evil.txt": b"evil",
        })
        manifest = _fixture_manifest(archive)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExampleFetchError) as ctx:
                fetch_example(
                    "fixture-board", cache_dir=tmp, manifest=manifest,
                    opener=lambda url: io.BytesIO(archive))
            self.assertEqual(ctx.exception.code, "unsafe_archive")
            self.assertFalse((Path(tmp) / "evil.txt").exists())
            self.assertFalse((Path(tmp) / "fixture-board").exists())

    def test_network_failure_structured(self) -> None:
        archive = self._archive()
        manifest = _fixture_manifest(archive)

        def dead(url):
            raise OSError("connection refused")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExampleFetchError) as ctx:
                fetch_example(
                    "fixture-board", cache_dir=tmp, manifest=manifest, opener=dead)
            self.assertEqual(ctx.exception.code, "download_failed")
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_unknown_slug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExampleFetchError) as ctx:
                fetch_example("nope", cache_dir=tmp)
            self.assertEqual(ctx.exception.code, "unknown_example")


class TestCli(unittest.TestCase):
    @mock.patch("sys.stdin", io.StringIO())
    def test_examples_list_and_fetch_confirmation_gate(self) -> None:
        from layout_polish.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(main(["examples", "list", "--cache-dir", tmp]), 0)
            self.assertEqual(main(["examples", "status", "--cache-dir", tmp]), 0)
            # Non-interactive fetch without --yes: confirmation required,
            # exit 2, zero download.
            self.assertEqual(
                main(["examples", "fetch", "minif405-hd", "--cache-dir", tmp]), 2)
            self.assertFalse((Path(tmp) / "minif405-hd").exists())

    def test_interactive_eof_cancels_download(self) -> None:
        from layout_polish.cli import main

        with tempfile.TemporaryDirectory() as tmp, mock.patch("sys.stdin") as stdin, \
                mock.patch("builtins.input", side_effect=EOFError):
            stdin.isatty.return_value = True
            self.assertEqual(main(["examples", "fetch", "minif405-hd", "--cache-dir", tmp]), 2)
            self.assertFalse((Path(tmp) / "minif405-hd").exists())


class TestStudioBackend(unittest.TestCase):
    def test_examples_list_and_confirm_gate(self) -> None:
        from layout_polish.server.app import BridgeBackend

        with tempfile.TemporaryDirectory() as tmp:
            backend = BridgeBackend(
                live_snapshot_dir=Path(tmp) / "snap",
                examples_cache_dir=Path(tmp) / "examples",
            )
            listing = backend.studio_examples()
            self.assertEqual(len(listing["bundled"]), 3)
            self.assertEqual(len(listing["downloadable"]), 6)
            refused = backend.studio_examples_fetch({"slug": "minif405-hd"})
            self.assertTrue(refused["confirmation_required"])
            self.assertFalse((Path(tmp) / "examples" / "minif405-hd").exists())


if __name__ == "__main__":
    unittest.main()
