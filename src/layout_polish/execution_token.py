"""Execution tokens binding an approved preview to the actual write (P0-1).

A token is a tamper-evident, content-addressed record of exactly what the
user approved: project/board fingerprint, command, normalized parameters,
selected finding ids and (when available) the preview ops hash. Applying
with a token whose binding no longer matches the recomputed state is
refused with ``AUTHORIZATION_STALE`` and zero writes. The checksum makes
casual tampering detectable; it is not a secret-key signature -- the
binding comparison against live state is the actual gate.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any

TOKEN_TTL_SECONDS = 1800
_VOLATILE_OPS_KEYS = {"batch_id", "payload_hash", "pcb_uuid"}


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_normalize(v) for v in value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def canonical_hash(value: Any) -> str:
    raw = json.dumps(_normalize(value), ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def fingerprint_paths(paths: list[str | Path]) -> str:
    parts = []
    for p in paths:
        path = Path(p)
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = "missing"
        parts.append(f"{path.name}:{digest}")
    return hashlib.sha256("\n".join(sorted(parts)).encode()).hexdigest()


def ops_hash(result: dict[str, Any]) -> str:
    """Hash of the preview ops in a service result (volatile ids stripped)."""
    collected: list[Any] = []
    for board in result.get("boards") or []:
        if not isinstance(board, dict):
            continue
        for key in ("canvas_ops",):
            ops = board.get(key)
            if isinstance(ops, dict):
                collected.append({k: v for k, v in ops.items()
                                  if k not in _VOLATILE_OPS_KEYS})
        for batch in board.get("canvas_ops_batches") or []:
            ops = batch.get("canvas_ops") if isinstance(batch, dict) else None
            if isinstance(ops, dict):
                collected.append({k: v for k, v in ops.items()
                                  if k not in _VOLATILE_OPS_KEYS})
        if not collected:
            # Disk selective dry-run: bind the batch plan instead.
            for batch in board.get("batches") or []:
                if isinstance(batch, dict):
                    collected.append({
                        "command": batch.get("command"),
                        "finding_ids": sorted(batch.get("finding_ids") or []),
                        "report_summary": batch.get("report_summary") or {},
                    })
    return canonical_hash(collected)


def issue_token(binding: dict[str, Any], *, ttl_seconds: int = TOKEN_TTL_SECONDS,
                now: float | None = None) -> str:
    payload = {
        "v": 1,
        "binding": _normalize(binding),
        "issued_at": int(now if now is not None else time.time()),
        "ttl": int(ttl_seconds),
        "nonce": secrets.token_hex(8),
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    checksum = hashlib.sha256(body).hexdigest()
    return base64.urlsafe_b64encode(body).decode() + "." + checksum


def verify_token(token: str | None, expected_binding: dict[str, Any],
                 *, now: float | None = None) -> tuple[bool, str]:
    """(ok, error_code). Codes: AUTHORIZATION_TOKEN_MISSING / _INVALID /
    _EXPIRED / AUTHORIZATION_STALE (binding mismatch)."""
    if not token:
        return False, "AUTHORIZATION_TOKEN_MISSING"
    try:
        body_b64, checksum = str(token).rsplit(".", 1)
        body = base64.urlsafe_b64decode(body_b64.encode())
        if hashlib.sha256(body).hexdigest() != checksum:
            return False, "AUTHORIZATION_TOKEN_INVALID"
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    issued = int(payload.get("issued_at") or 0)
    ttl = int(payload.get("ttl") or TOKEN_TTL_SECONDS)
    if (now if now is not None else time.time()) > issued + ttl:
        return False, "AUTHORIZATION_TOKEN_EXPIRED"
    bound = _normalize(payload.get("binding") or {})
    expected = _normalize(expected_binding)
    # Every expected field must match; the token may carry extra preview
    # evidence (ops_hash) that cannot be recomputed before execution.
    if any(bound.get(k) != v for k, v in expected.items()):
        return False, "AUTHORIZATION_STALE"
    return True, ""


def token_nonce(token: str | None) -> str:
    try:
        body = base64.urlsafe_b64decode(str(token).rsplit(".", 1)[0].encode())
        return str(json.loads(body.decode("utf-8")).get("nonce") or "")
    except Exception:
        return ""
