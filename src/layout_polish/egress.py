"""Unified data-egress gate (P1-12/P1-14).

Project-derived data may leave this machine only after the user has seen
an egress manifest (destination origin, vendor/model, purpose, data
categories, field list, estimated counts, sanitization state) and
confirmed it, or after an explicit non-interactive authorization flag.
A configured API key is configuration, not consent.

Consent is remembered by endpoint origin + vendor/model + project
fingerprint + data categories/fields.  Changing any of those requires a
fresh confirmation.  Explicit one-shot authorization (CLI/MCP flags) is
never persisted.  Every confirmation-required / authorized / refused
decision for a non-local destination is written to the Batch C audit log
with categories and counts only -- never payload content, full paths,
part lists, or keys.  If the audit log cannot be written, egress is
refused (fail closed).

Only loopback destinations count as local.  LAN hosts, ``*.local`` and
``0.0.0.0`` are treated as non-local: data sent there has left this
machine and needs the same confirmation as a cloud endpoint.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable

from layout_polish.audit_log import AuditLog, AuditLogError, default_audit_dir
from layout_polish.execution_token import canonical_hash

EGRESS_VERSION = 1
_ENV_CONSENT_FILE = "LAYOUT_POLISH_EGRESS_CONSENT_FILE"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# purpose -> (categories, fields, sanitization state).  Field names are
# categories of data, never values; the manifest shows exactly these.
PURPOSE_SPECS: dict[str, dict[str, Any]] = {
    "audit_semantics": {
        "label": "M4/M5 语义识别（差分对/功能域）",
        "categories": ["net_names", "component_identity", "schematic_blocks", "pin_names"],
        "fields": ["net_name", "designator", "model", "description",
                   "schematic_block_title", "pin_name", "pin_net", "pcb_title"],
        "sanitization": "secrets_redacted_only; project-derived names/models are NOT anonymized",
    },
    "pin_labels": {
        "label": "M1 排针/接口语义标脚",
        "categories": ["component_identity", "net_names", "pin_topology", "schematic_blocks"],
        "fields": ["designator", "model", "schematic_block_title", "interface_type",
                   "pin_net", "peer_designator", "peer_pin", "peer_pin_name",
                   "peer_model", "rule_label"],
        "sanitization": "secrets_redacted_only; project-derived names/models are NOT anonymized",
    },
    "advise": {
        "label": "整改建议生成",
        "categories": ["audit_findings", "net_names", "component_identity", "geometry_measurements"],
        "fields": ["finding_summary", "coordinates_mil", "layer_id", "net_name",
                   "designator", "model", "distance_mm", "skew_mm"],
        "sanitization": "secrets_redacted_only; findings/coordinates are NOT anonymized",
    },
    "evidence_qa": {
        "label": "Finding 证据问答（右侧栏）",
        "categories": ["audit_findings", "net_names", "component_identity",
                       "geometry_measurements"],
        "fields": ["finding_id", "rule_id", "finding_title", "finding_detail",
                   "evidence", "location", "target_ids", "before_after",
                   "unverified_items"],
        "sanitization": "secrets_redacted_only; evidence packet is NOT anonymized",
    },
    "chat_routing": {
        "label": "对话意图路由",
        "categories": ["user_text"],
        "fields": ["user_message_verbatim"],
        "sanitization": "none; the typed message is sent verbatim",
    },
    "workflow_planning": {
        "label": "工作流规划",
        "categories": ["user_text"],
        "fields": ["user_instruction_verbatim"],
        "sanitization": "none; the typed instruction is sent verbatim",
    },
    "connectivity_test": {
        "label": "模型连通性测试",
        "categories": ["connectivity_probe"],
        "fields": ["fixed_probe_text", "api_key_header"],
        "sanitization": "no project data; only a fixed probe text and the configured API key header",
    },
    "model_eval": {
        "label": "多模型横评（仓库公开样本）",
        "categories": ["sample_project_semantics", "net_names", "component_identity"],
        "fields": ["sample_board_name", "net_name", "designator", "model",
                   "schematic_block_title", "pin_name", "finding_summary"],
        "sanitization": "secrets_redacted_only; payload derives from bundled public samples",
    },
    "onsite_datasheet_fetch": {
        "label": "onsite 数据手册查询",
        "categories": ["part_identifiers"],
        "fields": ["mpn", "lcsc_number"],
        "sanitization": "identifiers only; no project name, designators, quantities or BOM combination",
    },
    "generic_llm": {
        "label": "LLM 调用",
        "categories": ["project_derived_text"],
        "fields": ["system_prompt", "user_prompt"],
        "sanitization": "secrets_redacted_only; prompt content is NOT anonymized",
    },
}


class EgressConfirmationRequired(RuntimeError):
    """Raised at the network exit when egress was not authorized."""

    def __init__(self, manifest: dict[str, Any]):
        self.manifest = manifest
        super().__init__(
            "云端数据出境未确认：已阻止发送到 "
            f"{manifest.get('destination_origin') or 'non-local endpoint'}"
            f"（{manifest.get('purpose_label') or manifest.get('purpose')}）。"
            "请先查看 egress 清单并确认，或改用离线 rules。"
        )


def is_loopback_url(base_url: str) -> bool:
    """True only for loopback destinations (localhost / 127.0.0.1 / ::1)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        host = (urllib.parse.urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def endpoint_origin(base_url: str) -> str:
    """scheme://host[:port] only -- never path, query, or userinfo."""
    raw = (base_url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip().lower()
    if not parsed.scheme or not host:
        return ""
    display_host = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        port = None
    return f"{parsed.scheme.lower()}://{display_host}" + (f":{port}" if port else "")


def _clean_str_list(values: Iterable[Any] | None) -> list[str]:
    out: list[str] = []
    for v in values or []:
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return sorted(out)


def build_manifest(
    *,
    purpose: str,
    destination_origin: str,
    vendor: str = "",
    model: str = "",
    project_fingerprint: str = "",
    counts: dict[str, Any] | None = None,
    extra_categories: Iterable[str] | None = None,
    extra_fields: Iterable[str] | None = None,
    destinations: Iterable[str] | None = None,
    items: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build the user-visible egress manifest (no payload values).

    ``items`` is only for onsite part identifiers the user must see
    locally before confirming; it is never written to the audit log.
    """
    spec = PURPOSE_SPECS.get(purpose) or PURPOSE_SPECS["generic_llm"]
    categories = _clean_str_list([*spec["categories"], *(extra_categories or [])])
    fields = _clean_str_list([*spec["fields"], *(extra_fields or [])])
    dests = _clean_str_list(destinations or ([destination_origin] if destination_origin else []))
    clean_counts = {
        str(k): int(v) for k, v in (counts or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    identity = {
        "v": EGRESS_VERSION,
        "purpose": purpose,
        "destination_origin": destination_origin,
        "destinations": dests,
        "vendor": vendor,
        "model": model,
        "project_fingerprint": project_fingerprint,
        "categories": categories,
        "fields": fields,
    }
    manifest: dict[str, Any] = {
        **identity,
        "manifest_id": canonical_hash(identity),
        "purpose_label": spec["label"],
        "counts": clean_counts,
        "sanitization": spec["sanitization"],
        "transport": ("plaintext_http" if destination_origin.startswith("http://")
                      and not is_loopback_url(destination_origin) else "https_or_loopback"),
        "is_local": bool(dests) and all(is_loopback_url(d) for d in dests),
        "never_contains": ["api_key_value_in_body", "full_file_paths", "raw_project_files"],
    }
    if manifest["transport"] == "plaintext_http":
        manifest["transport_warning"] = (
            "明文 HTTP：API Key 与数据在传输中可被窃听/篡改，仅在显式不安全开关下允许")
    if items is not None:
        manifest["items"] = [str(i) for i in items]
    return manifest


def manifest_for_endpoint(endpoint: Any, *, purpose: str,
                          project_fingerprint: str = "",
                          counts: dict[str, Any] | None = None) -> dict[str, Any]:
    return build_manifest(
        purpose=purpose,
        destination_origin=endpoint_origin(getattr(endpoint, "base_url", "")),
        vendor=str(getattr(endpoint, "vendor", "") or ""),
        model=str(getattr(endpoint, "model", "") or ""),
        project_fingerprint=project_fingerprint,
        counts=counts,
    )


def default_consent_path() -> Path:
    override = os.environ.get(_ENV_CONSENT_FILE)
    if override:
        return Path(override).expanduser()
    return default_audit_dir().parent / "egress_consents.json"


class ConsentStore:
    """Persisted egress consents: hashes/metadata only, no payloads."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path).expanduser() if path is not None else default_consent_path()

    def _load(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = raw.get("consents") if isinstance(raw, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"version": EGRESS_VERSION, "consents": rows},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

    @staticmethod
    def _key(manifest: dict[str, Any]) -> str:
        return canonical_hash({
            "destination_origin": manifest.get("destination_origin"),
            "destinations": manifest.get("destinations"),
            "vendor": manifest.get("vendor"),
            "model": manifest.get("model"),
            "project_fingerprint": manifest.get("project_fingerprint"),
            "categories": manifest.get("categories"),
            "fields": manifest.get("fields"),
        })

    def is_granted(self, manifest: dict[str, Any]) -> bool:
        cats = set(manifest.get("categories") or [])
        fields = set(manifest.get("fields") or [])
        for row in self._load():
            if (row.get("destination_origin") == manifest.get("destination_origin")
                    and row.get("destinations") == manifest.get("destinations")
                    and row.get("vendor") == manifest.get("vendor")
                    and row.get("model") == manifest.get("model")
                    and row.get("project_fingerprint") == manifest.get("project_fingerprint")
                    and cats <= set(row.get("categories") or [])
                    and fields <= set(row.get("fields") or [])):
                return True
        return False

    def grant(self, manifest: dict[str, Any]) -> None:
        rows = self._load()
        key = self._key(manifest)
        rows = [r for r in rows if r.get("consent_key") != key]
        rows.append({
            "consent_key": key,
            "manifest_id": manifest.get("manifest_id"),
            "destination_origin": manifest.get("destination_origin"),
            "destinations": manifest.get("destinations"),
            "vendor": manifest.get("vendor"),
            "model": manifest.get("model"),
            "project_fingerprint": manifest.get("project_fingerprint"),
            "categories": manifest.get("categories"),
            "fields": manifest.get("fields"),
            "granted_at": time.time(),
        })
        self._save(rows)


def _audit_event(manifest: dict[str, Any], *, event_type: str,
                 entrypoint: str, consent_source: str,
                 outcome: str = "") -> dict[str, Any]:
    # Categories/fields/counts only: no items, no payload, no paths, no keys.
    return {
        "event_type": event_type,
        "entrypoint": entrypoint,
        "project_fingerprint": manifest.get("project_fingerprint") or "no-project",
        "purpose": manifest.get("purpose"),
        "destination_origin": manifest.get("destination_origin"),
        "destinations": manifest.get("destinations"),
        "vendor": manifest.get("vendor"),
        "model": manifest.get("model"),
        "categories": manifest.get("categories"),
        "fields": manifest.get("fields"),
        "counts": manifest.get("counts"),
        "sanitization": manifest.get("sanitization"),
        "transport": manifest.get("transport"),
        "manifest_id": manifest.get("manifest_id"),
        "consent_source": consent_source,
        "outcome": outcome,
        "status": event_type.upper(),
    }


def record_egress_decision(manifest: dict[str, Any], *, decision: str,
                           entrypoint: str = "service",
                           audit_log: AuditLog | None = None,
                           outcome: str = "") -> str | None:
    """Append one egress decision event; returns an error string or None."""
    log = audit_log if audit_log is not None else AuditLog()
    try:
        log.append(_audit_event(
            manifest,
            event_type=f"egress_{decision}",
            entrypoint=entrypoint,
            consent_source=decision,
            outcome=outcome,
        ))
    except AuditLogError as exc:
        return str(exc)
    return None


def authorize_egress(
    manifest: dict[str, Any],
    *,
    explicit: bool = False,
    confirmation_ids: Iterable[str] | None = None,
    entrypoint: str = "service",
    audit_log: AuditLog | None = None,
    consent_store: ConsentStore | None = None,
) -> dict[str, Any]:
    """Decide whether this manifest may leave the machine.

    Returns ``{allowed, manifest, consent_source, reason}``.  Loopback
    destinations are always allowed and are not egress.  Non-local
    destinations need a stored consent, a confirmation id matching this
    exact manifest, or explicit one-shot authorization.  The decision is
    audit-logged before any network call; an unwritable audit log
    refuses egress.
    """
    if manifest.get("is_local"):
        return {"allowed": True, "manifest": manifest,
                "consent_source": "loopback", "reason": "loopback destination"}
    store = consent_store if consent_store is not None else ConsentStore()
    confirmed = str(manifest.get("manifest_id") or "") in {
        str(c) for c in (confirmation_ids or []) if str(c).strip()
    }
    if confirmed:
        source = "user_confirmation"
    elif explicit:
        source = "explicit_flag"
    elif store.is_granted(manifest):
        source = "stored_consent"
    else:
        err = record_egress_decision(
            manifest, decision="confirmation_required",
            entrypoint=entrypoint, audit_log=audit_log)
        return {"allowed": False, "manifest": manifest,
                "consent_source": "none",
                "reason": "egress_confirmation_required",
                **({"audit_error": err} if err else {})}
    err = record_egress_decision(
        manifest, decision="authorized", entrypoint=entrypoint,
        audit_log=audit_log, outcome=source)
    if err:
        return {"allowed": False, "manifest": manifest,
                "consent_source": source,
                "reason": "audit_log_unavailable", "audit_error": err}
    if confirmed:
        try:
            store.grant(manifest)
        except OSError as exc:
            return {"allowed": False, "manifest": manifest,
                    "consent_source": source,
                    "reason": "consent_store_unavailable",
                    "audit_error": str(exc)}
    return {"allowed": True, "manifest": manifest,
            "consent_source": source, "reason": "authorized"}


def authorized_endpoint(endpoint: Any, decision: dict[str, Any]) -> Any:
    """Copy of ``endpoint`` stamped as egress-authorized for this manifest."""
    if not decision.get("allowed"):
        return endpoint
    return replace(
        endpoint,
        egress_authorized=True,
        egress_manifest_id=str(decision["manifest"].get("manifest_id") or ""),
    )


def fingerprint_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()
