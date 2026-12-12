"""P1-12: cloud-egress confirmation, no auto-switch, audit trail.

Mock-network proof: unconfirmed non-local egress makes zero requests;
confirmed egress sends only manifest-described categories; endpoint /
project / category changes require reconfirmation; loopback bypasses,
LAN/*.local/0.0.0.0 do not.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from layout_polish import services
from layout_polish.agent.llm_client import (
    ENV_LLM_API_KEY,
    ENV_LLM_BASE_URL,
    ENV_LLM_MODEL,
    ModelEndpoint,
    call_chat_completion,
    is_local_base_url,
    test_endpoint,
)
from layout_polish.audit_log import AuditLog
from layout_polish.egress import (
    ConsentStore,
    EgressConfirmationRequired,
    authorize_egress,
    manifest_for_endpoint,
)
from layout_polish.server.app import BridgeBackend

REPO = Path(__file__).resolve().parents[1]
SAMPLE = REPO / "samples" / "usb_hub_board"


def cloud_endpoint(**kw) -> ModelEndpoint:
    base = dict(vendor="TestCloud", model="test-model",
                base_url="https://cloud.example.com/v1",
                api_key_env=ENV_LLM_API_KEY)
    base.update(kw)
    return ModelEndpoint(**base)


class EgressGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.audit = AuditLog(root / "audit")
        self.store = ConsentStore(root / "consents.json")
        env = mock.patch.dict(os.environ, {
            ENV_LLM_API_KEY: "test-key-not-real",
            "LAYOUT_POLISH_EGRESS_CONSENT_FILE": str(root / "consents.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_loopback_only_counts_as_local(self):
        self.assertTrue(is_local_base_url("http://127.0.0.1:11434/v1"))
        self.assertTrue(is_local_base_url("http://localhost:11434/v1"))
        self.assertTrue(is_local_base_url("http://[::1]:11434/v1"))
        for url in ("http://192.168.1.20:11434/v1", "http://printer.local:11434/v1",
                    "http://0.0.0.0:11434/v1", "https://cloud.example.com/v1"):
            self.assertFalse(is_local_base_url(url), url)

    def test_unconfirmed_call_makes_zero_requests(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            with self.assertRaises(EgressConfirmationRequired) as ctx:
                call_chat_completion(cloud_endpoint(), "sys", "user")
        urlopen.assert_not_called()
        manifest = ctx.exception.manifest
        self.assertEqual(manifest["destination_origin"], "https://cloud.example.com")
        self.assertNotIn("/v1", manifest["destination_origin"])

    def test_unconfirmed_test_endpoint_zero_requests(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            with self.assertRaises(EgressConfirmationRequired):
                test_endpoint(cloud_endpoint(), audit_log=self.audit, entrypoint="test")
        urlopen.assert_not_called()

    def test_confirmation_persists_and_subset_is_granted(self):
        ep = cloud_endpoint()
        manifest = manifest_for_endpoint(
            ep, purpose="audit_semantics", project_fingerprint="fp1",
            counts={"boards": 1})
        decision = authorize_egress(
            manifest, confirmation_ids=[manifest["manifest_id"]],
            entrypoint="test", audit_log=self.audit, consent_store=self.store)
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["consent_source"], "user_confirmation")
        # Same endpoint/project, subset categories -> stored consent.
        smaller = dict(manifest)
        smaller["categories"] = manifest["categories"][:1]
        smaller["fields"] = manifest["fields"][:1]
        again = authorize_egress(
            smaller, entrypoint="test", audit_log=self.audit,
            consent_store=self.store)
        self.assertTrue(again["allowed"])
        self.assertEqual(again["consent_source"], "stored_consent")

    def test_endpoint_project_category_change_reconfirms(self):
        ep = cloud_endpoint()
        manifest = manifest_for_endpoint(
            ep, purpose="audit_semantics", project_fingerprint="fp1")
        authorize_egress(manifest, confirmation_ids=[manifest["manifest_id"]],
                         entrypoint="test", audit_log=self.audit,
                         consent_store=self.store)
        variants = [
            manifest_for_endpoint(cloud_endpoint(base_url="https://other.example.com/v1"),
                                  purpose="audit_semantics", project_fingerprint="fp1"),
            manifest_for_endpoint(ep, purpose="audit_semantics",
                                  project_fingerprint="fp2"),
            manifest_for_endpoint(ep, purpose="pin_labels", project_fingerprint="fp1"),
            manifest_for_endpoint(cloud_endpoint(model="other-model"),
                                  purpose="audit_semantics", project_fingerprint="fp1"),
        ]
        for variant in variants:
            decision = authorize_egress(
                variant, entrypoint="test", audit_log=self.audit,
                consent_store=self.store)
            self.assertFalse(decision["allowed"], variant)

    def test_explicit_flag_is_one_shot_not_persisted(self):
        manifest = manifest_for_endpoint(
            cloud_endpoint(), purpose="advise", project_fingerprint="fp1")
        decision = authorize_egress(
            manifest, explicit=True, entrypoint="test",
            audit_log=self.audit, consent_store=self.store)
        self.assertTrue(decision["allowed"])
        self.assertFalse(self.store.is_granted(manifest))
        again = authorize_egress(
            manifest, entrypoint="test", audit_log=self.audit,
            consent_store=self.store)
        self.assertFalse(again["allowed"])

    def test_audit_log_has_categories_only(self):
        manifest = manifest_for_endpoint(
            cloud_endpoint(), purpose="audit_semantics",
            project_fingerprint="fp1", counts={"boards": 1, "nets": 42})
        authorize_egress(manifest, entrypoint="test", audit_log=self.audit,
                         consent_store=self.store)
        authorize_egress(manifest, confirmation_ids=[manifest["manifest_id"]],
                         entrypoint="test", audit_log=self.audit,
                         consent_store=self.store)
        files = list((Path(self._tmp.name) / "audit").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertIn("egress_confirmation_required", text)
        self.assertIn("egress_authorized", text)
        self.assertIn("net_names", text)
        self.assertNotIn("test-key-not-real", text)
        self.assertNotIn(str(SAMPLE), text)
        for line in text.splitlines():
            event = json.loads(line)
            self.assertNotIn("items", event)
            self.assertNotIn("payload", event)

    def test_audit_failure_refuses_egress(self):
        broken = mock.Mock()
        from layout_polish.audit_log import AuditLogError
        broken.append.side_effect = AuditLogError("disk full")
        manifest = manifest_for_endpoint(
            cloud_endpoint(), purpose="advise", project_fingerprint="fp1")
        decision = authorize_egress(
            manifest, explicit=True, entrypoint="test",
            audit_log=broken, consent_store=self.store)
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason"], "audit_log_unavailable")


class ServiceEgressTests(unittest.TestCase):
    """Real sample board: unconfirmed cloud audit falls back to rules."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.audit = AuditLog(root / "audit")
        env = mock.patch.dict(os.environ, {
            ENV_LLM_API_KEY: "test-key-not-real",
            ENV_LLM_BASE_URL: "https://cloud.example.com/v1",
            ENV_LLM_MODEL: "test-model",
            "LAYOUT_POLISH_EGRESS_CONSENT_FILE": str(root / "consents.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_real_board_unconfirmed_fallback_zero_requests(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            report = services.build_audit_report(
                SAMPLE, vendor="llm", audit_log=self.audit,
                egress_entrypoint="test")
        urlopen.assert_not_called()
        self.assertEqual(report["egress"]["status"],
                         "confirmation_required_fallback_rules")
        manifest = report["egress"]["manifest"]
        self.assertEqual(manifest["purpose"], "audit_semantics")
        self.assertGreaterEqual(manifest["counts"]["boards"], 1)
        self.assertGreater(manifest["counts"]["components"], 0)
        self.assertTrue(any("未发送" in n for n in report["notices"]))

    def test_real_board_confirmed_sends_only_manifest_fields(self):
        # First pass to obtain the exact manifest the user would see.
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen"):
            first = services.build_audit_report(
                SAMPLE, vendor="llm", audit_log=self.audit,
                egress_entrypoint="test")
        manifest = first["egress"]["manifest"]
        sent: list[dict] = []

        def fake_urlopen(req, timeout=None):
            sent.append(json.loads(req.data.decode("utf-8")))

            class Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"choices": [{"message": {
                        "content": "{}"}}]}).encode("utf-8")
            return Resp()

        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen",
                        side_effect=fake_urlopen):
            report = services.build_audit_report(
                SAMPLE, vendor="llm", audit_log=self.audit,
                egress_confirmation_ids=[manifest["manifest_id"]],
                egress_entrypoint="test")
        self.assertEqual(report["egress"]["status"], "authorized")
        self.assertTrue(sent, "confirmed egress should reach the endpoint")
        for body in sent:
            self.assertEqual(set(body), {"model", "temperature", "messages"})
            blob = json.dumps(body)
            self.assertNotIn("test-key-not-real", blob)
            self.assertNotIn(str(SAMPLE), blob)


class ServerEgressTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {
            ENV_LLM_API_KEY: "test-key-not-real",
            ENV_LLM_BASE_URL: "https://cloud.example.com/v1",
            ENV_LLM_MODEL: "test-model",
            "LAYOUT_POLISH_EGRESS_CONSENT_FILE": str(root / "consents.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)
        self.backend = BridgeBackend(
            live_snapshot_dir=root / "live", audit_dir=root / "audit",
            studio_workspace_dir=root / "studio")

    def test_models_default_rules_never_auto_switch(self):
        models = self.backend.models()
        self.assertEqual(models["default_model_id"], "rules")
        self.assertTrue(models["never_auto_switch"])

    def test_run_audit_unconfirmed_blocks_before_execution(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            res = self.backend.run({
                "command": "audit", "project": str(SAMPLE),
                "model": "llm", "options": {}, "dry_run": True})
        urlopen.assert_not_called()
        self.assertTrue(res["egress_confirmation_required"])
        self.assertEqual(res["egress_manifest"]["purpose"], "audit_semantics")
        self.assertFalse(res["pending_write"])

    def test_chat_routing_unconfirmed_zero_requests(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            res = self.backend.chat({
                "message": "帮我体检这块板", "project": str(SAMPLE),
                "model": "llm"})
        urlopen.assert_not_called()
        self.assertTrue(res["egress_confirmation_required"])
        self.assertEqual(res["egress_manifest"]["purpose"], "chat_routing")
        self.assertIn("user_message_verbatim", res["egress_manifest"]["fields"])

    def test_test_model_unconfirmed_zero_requests(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            res = self.backend.test_model("llm")
        urlopen.assert_not_called()
        self.assertTrue(res["egress_confirmation_required"])
        self.assertEqual(res["egress_manifest"]["purpose"], "connectivity_test")

    def test_studio_geometry_unconfirmed_returns_rules_bundle(self):
        with mock.patch("layout_polish.agent.llm_client.urllib.request.urlopen") as urlopen:
            bundle = self.backend.studio_geometry(str(SAMPLE), vendor="llm")
        urlopen.assert_not_called()
        self.assertTrue(bundle["egress_confirmation_required"])
        self.assertIn("geometry", bundle)
        self.assertEqual(bundle["egress_manifest"]["purpose"], "audit_semantics")


class FrontendStaticTests(unittest.TestCase):
    def test_plugin_copies_have_no_auto_switch_and_confirm_flow(self):
        app_js = (REPO / "src/layout_polish/server/static/app.js").read_text(encoding="utf-8")
        iframe = (REPO / "extensions/layout-polish-eext/iframe/index.html").read_text(encoding="utf-8")
        dist = (REPO / "extensions/layout-polish-eext/dist/index.js").read_text(encoding="utf-8")
        for name, text in (("app.js", app_js), ("iframe", iframe)):
            self.assertIn("neverAutoSwitchCloud", text, name)
            self.assertIn("apiRequestWithEgress", text, name)
            self.assertIn("永不自动切换到云端模型", text, name)
            self.assertNotIn(
                'if (state.model === "rules" && !state.modelManuallyChosen && recModel)',
                text, name)
        # dist/index.js is the extension entry/RPC copy: it has no model
        # selection or chat/run surface at all, so there is nothing to
        # auto-switch there (verified, not assumed).
        self.assertNotIn("modelManuallyChosen", dist)
        self.assertNotIn("/api/chat", dist)

    def test_studio_source_and_bundle(self):
        app = (REPO / "studio/src/App.tsx").read_text(encoding="utf-8")
        client = (REPO / "studio/src/api/client.ts").read_text(encoding="utf-8")
        drawer = (REPO / "studio/src/components/ContextDrawer.tsx").read_text(encoding="utf-8")
        self.assertIn("neverAutoSwitchCloud", app)
        self.assertIn("postWithEgress", client)
        self.assertIn("永不自动切换到云端模型", drawer)
        bundle = "".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in (REPO / "src/layout_polish/studio/web_dist/assets").glob("*.js"))
        self.assertIn("永不自动切换到云端模型", bundle)


if __name__ == "__main__":
    unittest.main()
