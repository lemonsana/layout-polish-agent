"""P1-13: .epro2 sanitization scope + entry-point consistency.

Planted sensitive strings across DOCHEAD/META/ATTR/TEXT/STRING must not
survive a residual scan of every output file and filename; Studio, CLI
and MCP must produce the same sanitized field set; retain-original is
explicit and recorded; sharing tier is stricter than local.
"""
from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from layout_polish.cli import main as cli_main
from layout_polish.mcp_server import McpServer
from layout_polish.parser.epro2_unpacker import unpack_epro2_with_manifest
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.studio.workspace import StudioWorkspaceManager

REPO = Path(__file__).resolve().parents[1]
SECRETS = [
    "SecretProjectXYZ", "SecretCompanyXYZ",
    "SecretAuthorXYZ", "SecretCopyrightXYZ", "SecretRemarkXYZ",
    "secret-user-xyz", "C:/Users/secret-xyz/board",
    "secret-xyz@example.com", "sk-secretxyz123456",
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",  # planted cloud uuid
]


def _line(rec_type: str, inner: dict, rec_id: str = "1") -> str:
    outer = {"type": rec_type, "id": rec_id, "ticket": 1}
    return (json.dumps(outer, ensure_ascii=False) + "||"
            + json.dumps(inner, ensure_ascii=False) + "|")


def make_epro2(path: Path) -> Path:
    uuid = "a" * 32
    lines = [
        _line("DOCHEAD", {"docType": "BOARD", "uuid": uuid, "client": "secret-client",
                          "version": "v-secret", "updateTime": 123,
                          "user": {"name": "secret-user-xyz",
                                   "email": "secret-xyz@example.com"}}),
        _line("META", {"title": "MainBoardV2", "remark": "SecretRemarkXYZ"}),
        _line("DOCHEAD", {"docType": "SCH", "uuid": "b" * 32, "user": {}}),
        _line("META", {"title": "SchematicMain", "board": uuid, "source": uuid}),
        _line("DOCHEAD", {"docType": "SCH_PAGE", "uuid": "c" * 32, "user": {}}),
        _line("META", {"title": "PageMain", "schematic": "b" * 32,
                       "source": uuid}),
        _line("ATTR", {"key": "Company", "value": "SecretCompanyXYZ", "x": 0, "y": 0}),
        _line("ATTR", {"key": "Copyright", "value": "SecretCopyrightXYZ", "x": 0, "y": 0}),
        _line("ATTR", {"key": "Author", "value": "SecretAuthorXYZ", "x": 0, "y": 0}),
        _line("ATTR", {"key": "@Project Name", "value": "SecretProjectXYZ", "x": 0, "y": 0}),
        _line("ATTR", {"key": "TotallyUnknownKey", "value": "SecretRemarkXYZ", "x": 0, "y": 0}),
        _line("ATTR", {"key": "api_key", "value": "sk-secretxyz123456", "x": 0, "y": 0}),
        _line("ATTR", {"key": "Device", "value": "STM32F103C8T6", "x": 0, "y": 0}),
        _line("ATTR", {"key": "Designator", "value": "U1", "x": 0, "y": 0}),
        _line("TEXT", {"value": "SecretCompanyXYZ notes", "x": 0, "y": 0}),
        _line("DOCHEAD", {"docType": "PCB", "uuid": "d" * 32, "client": "secret-client",
                          "version": "v-secret", "updateTime": 9,
                          "user": {"name": "secret-user-xyz"}}),
        _line("META", {"title": "PcbMain", "board": uuid, "source": uuid}),
        _line("STRING", {"text": "SecretCompanyXYZ", "layerId": 3, "x": 0, "y": 0}),
        _line("ATTR", {"key": "Title", "value": "C:/Users/secret-xyz/board", "x": 0, "y": 0}),
        _line("ATTR", {"key": "Device", "value": "AMS1117-3.3", "x": 0, "y": 0}),
    ]
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("project.epru", "\n".join(lines) + "\n")
    return path


def residual_scan(root: Path) -> list[str]:
    hits = []
    for f in sorted(root.rglob("*")):
        rel = str(f.relative_to(root))
        for secret in SECRETS + ["SecretSchXYZ", "SecretPageXYZ", "SecretPcbXYZ",
                                 "secret-client", "v-secret"]:
            if secret in rel:
                hits.append(f"filename:{rel}:{secret}")
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace")
            for secret in SECRETS + ["secret-client", "v-secret"]:
                if secret in text:
                    hits.append(f"{rel}:{secret}")
    return hits


def field_set(root: Path) -> dict[str, str]:
    """Relative file -> content with volatile manifest timestamps removed."""
    out = {}
    for f in sorted(root.rglob("*")):
        if not f.is_file():
            continue
        rel = str(f.relative_to(root))
        text = f.read_text(encoding="utf-8", errors="replace")
        if rel.endswith(".eprj3"):
            data = json.loads(text)
            data.pop("created_at", None)
            data.pop("updated_at", None)
            text = json.dumps(data, ensure_ascii=False, sort_keys=True)
        out[rel] = text
    return out


class SanitizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.epro2 = make_epro2(self.root / "SecretProjectXYZ.epro2")

    def test_residual_scan_local_tier(self):
        out = self.root / "out"
        manifest, san = unpack_epro2_with_manifest(
            self.epro2, out, project_name="SecretProjectXYZ")
        self.assertEqual(residual_scan(out), [])
        self.assertTrue(san["sanitized"])
        self.assertFalse(san["retain_original"])
        self.assertEqual(san["tier"], "local")
        self.assertGreater(san["total"], 0)
        for category in ("dochead_user", "attr_identity",
                         "attr_secret", "uuid_remapped"):
            self.assertIn(category, san["removed_or_replaced"], category)
        # Manifest never echoes originals.
        self.assertNotIn("Secret", json.dumps(san))
        # Local tier retains device models for audit; project loads.
        blob = "\n".join(field_set(out).values())
        self.assertIn("STM32F103C8T6", blob)
        # Local tier retains structural titles (audit keys), sharing not.
        self.assertIn("PcbMain", blob)
        proj = load_eprj3_project(manifest)
        self.assertEqual(proj.name, "Project")

    def test_sharing_tier_stricter(self):
        out = self.root / "sharing"
        _manifest, san = unpack_epro2_with_manifest(
            self.epro2, out, sanitize_tier="sharing")
        self.assertEqual(residual_scan(out), [])
        blob = "\n".join(field_set(out).values())
        self.assertNotIn("STM32F103C8T6", blob)
        self.assertNotIn("AMS1117-3.3", blob)
        self.assertNotIn("PcbMain", blob)
        self.assertNotIn("MainBoardV2", blob)
        self.assertIn("attr_sharing_device", san["removed_or_replaced"])
        self.assertIn("meta_title", san["removed_or_replaced"])
        self.assertIn("attr_unknown", san["removed_or_replaced"])

    def test_retain_original_explicit_and_recorded(self):
        out = self.root / "raw"
        _manifest, san = unpack_epro2_with_manifest(
            self.epro2, out, project_name="SecretProjectXYZ", sanitize=False)
        self.assertTrue(san["retain_original"])
        self.assertFalse(san["sanitized"])
        self.assertTrue(residual_scan(out), "retain must actually retain")

    def test_entry_points_consistent(self):
        # CLI
        cli_out = self.root / "cli"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["unpack", str(self.epro2), "-o", str(cli_out),
                           "--name", "SecretProjectXYZ"])
        self.assertEqual(rc, 0)
        cli_payload = json.loads(buf.getvalue())
        self.assertTrue(cli_payload["sanitization"]["sanitized"])
        # MCP
        mcp_out = self.root / "mcp"
        server = McpServer()
        result = server.dispatch_tool("unpack_project", {
            "epro2": str(self.epro2), "output": str(mcp_out),
            "name": "SecretProjectXYZ"})
        self.assertTrue(result["sanitization"]["sanitized"])
        # Studio workspace (default sanitize)
        manager = StudioWorkspaceManager(workspace_dir=self.root / "studio")
        imported = manager.import_epro2_base64(
            "SecretProjectXYZ.epro2",
            base64.b64encode(self.epro2.read_bytes()).decode("ascii"))
        self.assertTrue(imported["unpack"]["sanitized"])
        studio_out = Path(imported["unpack"]["output_dir"])
        self.assertEqual(field_set(cli_out), field_set(mcp_out))
        self.assertEqual(field_set(cli_out), field_set(studio_out))
        for root in (cli_out, mcp_out, studio_out):
            self.assertEqual(residual_scan(root), [])

    def test_studio_frontend_defaults_sanitized(self):
        client = (REPO / "studio/src/api/client.ts").read_text(encoding="utf-8")
        app = (REPO / "studio/src/App.tsx").read_text(encoding="utf-8")
        self.assertIn("sanitize = true", client)
        self.assertIn("importEpro2(filename, b64, true)", app)
        self.assertIn("导入已脱敏", app)
        bundle = "".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in (REPO / "src/layout_polish/studio/web_dist/assets").glob("*.js"))
        self.assertIn("导入已脱敏", bundle)


if __name__ == "__main__":
    unittest.main()
