"""P1-14: onsite outbound confirmation.

plan is local-only by default (zero requests); unconfirmed fetch makes
zero requests and returns the manifest; confirmed queries carry only
part identifiers (no project/designator/quantity/BOM data); local cache
is preferred; audit log records categories/counts, never the part list.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from layout_polish.audit_log import AuditLog
from layout_polish.cli import main as cli_main
from layout_polish.onsite.fetch import fetch_datasheet
from layout_polish.onsite.pipeline import run_onsite
from layout_polish.parser.eprj3_loader import load_eprj3_project

REPO = Path(__file__).resolve().parents[1]
SAMPLE = REPO / "samples" / "usb_hub_board"


class OnsiteEgressTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.audit = AuditLog(self.root / "audit")
        env = mock.patch.dict(os.environ, {
            "LAYOUT_POLISH_EGRESS_CONSENT_FILE": str(self.root / "consents.json"),
            "LAYOUT_POLISH_AUDIT_DIR": str(self.root / "audit"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_fetch_unconfirmed_zero_requests(self):
        with mock.patch("layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            result = fetch_datasheet(
                "STM32F405RGT6", lcsc="C123456", work_dir=self.root / "w",
                audit_log=self.audit, entrypoint="test")
        urlopen.assert_not_called()
        self.assertEqual(result.status, "egress_unconfirmed")
        manifest = result.egress_manifest
        self.assertEqual(manifest["items"], ["STM32F405RGT6", "C123456"])
        self.assertIn("https://www.lcsc.com", manifest["destinations"])
        self.assertIn("https://www.st.com", manifest["destinations"])
        self.assertIn("https://www.ti.com", manifest["destinations"])
        self.assertEqual(manifest["categories"], ["part_identifiers"])

    def test_fetch_confirmed_urls_carry_identifiers_only(self):
        urls: list[str] = []

        def fake_get(url, method="GET"):
            urls.append(url)
            if method == "HEAD" and "st.com" in url:
                return 200, {}, b""
            if method == "GET":
                return 200, {}, b"%PDF-fake"
            return 404, {}, b""

        with mock.patch("layout_polish.onsite.fetch.default_http_get",
                        side_effect=fake_get):
            # default_http_get is only used when http_get is None; patch
            # urlopen instead to exercise the real gate path.
            pass
        with mock.patch(
                "layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            def fake_urlopen(req, timeout=None):
                urls.append(req.full_url)

                class Resp:
                    status = 200
                    headers = {}

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self, n=-1):
                        return b"%PDF-fake"
                return Resp()
            urlopen.side_effect = fake_urlopen
            result = fetch_datasheet(
                "STM32F405RGT6", work_dir=self.root / "w2",
                allow_outbound=True, audit_log=self.audit, entrypoint="test")
        self.assertEqual(result.status, "downloaded")
        self.assertTrue(urls)
        for url in urls:
            self.assertIn("stm32f405rgt6", url.lower())
            for forbidden in ("usb_hub", "U1", "quantity", "bom", "designator"):
                self.assertNotIn(forbidden, url.lower())

    def test_local_cache_preferred_zero_requests(self):
        work = self.root / "cache"
        work.mkdir()
        (work / "stm32f405rgt6.pdf").write_bytes(b"%PDF-cached")
        with mock.patch("layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            result = fetch_datasheet(
                "STM32F405RGT6", work_dir=work,
                audit_log=self.audit, entrypoint="test")
        urlopen.assert_not_called()
        self.assertEqual(result.status, "downloaded")
        self.assertIn("cache", result.note.lower())

    def test_plan_default_local_only_real_board(self):
        project = load_eprj3_project(SAMPLE)
        with mock.patch("layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            plan = run_onsite(
                project, work_dir=self.root / "work",
                out_dir=self.root / "out", audit_log=self.audit,
                entrypoint="test")
        urlopen.assert_not_called()
        self.assertFalse(plan["fetch_requested"])
        self.assertFalse(plan["egress_confirmation_required"])
        if plan["models"]:
            self.assertIsNotNone(plan["egress_manifest"])
            self.assertEqual(
                plan["egress_manifest"]["items"],
                sorted(m["model"] for m in plan["models"]))

    def test_plan_fetch_unconfirmed_zero_requests(self):
        project = load_eprj3_project(SAMPLE)
        with mock.patch("layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            plan = run_onsite(
                project, work_dir=self.root / "work2",
                out_dir=self.root / "out2", do_fetch=True,
                audit_log=self.audit, entrypoint="test")
        urlopen.assert_not_called()
        if plan["models"]:
            self.assertTrue(plan["egress_confirmation_required"])
            self.assertTrue(all(
                m["status"] == "pending-egress-confirmation"
                for m in plan["models"]))

    def test_cli_fetch_unconfirmed_exit2_manifest(self):
        buf = io.StringIO()
        with mock.patch("layout_polish.onsite.fetch.urllib.request.urlopen") as urlopen:
            with redirect_stdout(buf):
                rc = cli_main([
                    "constraint-sheets", "fetch", "--mpn", "STM32F405RGT6",
                    "--lcsc", "C123456", "--work-dir", str(self.root / "cli")])
        urlopen.assert_not_called()
        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["egress_confirmation_required"])
        self.assertEqual(payload["egress_manifest"]["items"],
                         ["STM32F405RGT6", "C123456"])

    def test_audit_log_no_part_list(self):
        fetch_datasheet("STM32F405RGT6", lcsc="C123456",
                        work_dir=self.root / "w3",
                        audit_log=self.audit, entrypoint="test")
        files = list((self.root / "audit").glob("*.jsonl"))
        self.assertTrue(files)
        text = "".join(f.read_text(encoding="utf-8") for f in files)
        self.assertIn("onsite_datasheet_fetch", text)
        self.assertIn("part_identifiers", text)
        self.assertNotIn("STM32F405RGT6", text)
        self.assertNotIn("C123456", text)


if __name__ == "__main__":
    unittest.main()
