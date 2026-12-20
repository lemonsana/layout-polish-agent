"""Execution tokens binding an approved preview to the actual write (P0-1).

A token is an HMAC-authenticated record of exactly what the user approved:
project/board fingerprint, command, normalized parameters, selected finding
ids and (when available) the preview ops hash.  Issuing a token also creates
a short-lived server-side "pending operation" record in the lease directory;
verification requires the signature, the complete binding, the pending
operation and an unconsumed nonce to all agree.  Any mismatch is refused with
zero writes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from layout_polish.state_dir import mark_state_root_unwritable, state_root

TOKEN_TTL_SECONDS = 1800
TOKEN_VERSION = 2
_MAX_CLOCK_SKEW_SECONDS = 60
_OPERATION_RETENTION_SECONDS = 7 * 86400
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


# -- signing key ---------------------------------------------------------
def _lease_base() -> Path:
    override = os.environ.get("LAYOUT_POLISH_LEASE_DIR")
    if override:
        return Path(override).expanduser()
    audit_override = os.environ.get("LAYOUT_POLISH_AUDIT_DIR")
    if audit_override:
        return Path(audit_override).expanduser().parent / "leases"
    return state_root() / "leases"


def _secret_key_path() -> Path:
    return _lease_base() / "secrets" / "execution_token.key"


def _load_or_create_key() -> bytes:
    direct = os.environ.get("LAYOUT_POLISH_TOKEN_SECRET")
    if direct:
        return hashlib.sha256(direct.encode("utf-8")).digest()
    path = _secret_key_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            key = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"execution token signing key unreadable: {exc}") from exc
        if len(key) < 32:
            raise ValueError("execution token signing key is corrupt")
        return key
    except OSError as exc:
        raise ValueError(f"execution token signing key unavailable: {exc}") from exc
    key = secrets.token_bytes(32)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValueError(f"execution token signing key unavailable: {exc}") from exc
    return key


# -- pending operation registry -----------------------------------------
def _operations_dir() -> Path:
    return _lease_base() / "operations"


def _operation_path(nonce: str) -> Path:
    return _operations_dir() / f"{hashlib.sha256(nonce.encode('utf-8')).hexdigest()}.json"


def _nonce_marker_path(nonce: str) -> Path:
    return _lease_base() / "nonces" / f"{hashlib.sha256(nonce.encode('utf-8')).hexdigest()}.json"


def _write_json_atomic(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prune_operations(now_real: float) -> None:
    directory = _operations_dir()
    if not directory.is_dir():
        return
    try:
        for item in directory.glob("*.json"):
            try:
                if now_real - item.stat().st_mtime > _OPERATION_RETENTION_SECONDS:
                    item.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def mark_operation_consumed(nonce_or_token: str | None, *,
                            consumed_at: float | None = None) -> None:
    """Mark the pending operation consumed (best effort after nonce claim)."""
    nonce = token_nonce(nonce_or_token) if "." in str(nonce_or_token or "") else str(nonce_or_token or "")
    if not nonce:
        return
    path = _operation_path(nonce)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(record, dict):
        return
    record["consumed_at"] = float(consumed_at if consumed_at is not None else time.time())
    record["status"] = "CONSUMED"
    try:
        _write_json_atomic(path, record)
    except OSError:
        pass


def _sign(body: bytes, key: bytes) -> str:
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def issue_token(binding: dict[str, Any], *, ttl_seconds: int = TOKEN_TTL_SECONDS,
                now: float | None = None, ops_hash: str | None = None) -> str:
    if int(ttl_seconds) <= 0 or int(ttl_seconds) > TOKEN_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be within 1..{TOKEN_TTL_SECONDS}")
    normalized = _normalize(binding)
    if not isinstance(normalized, dict):
        normalized = {}
    if not normalized:
        raise ValueError("execution token binding must not be empty")
    binding_ops = normalized.pop("ops_hash", None)
    effective_ops = str(ops_hash if ops_hash is not None else (binding_ops or ""))
    issued = int(now if now is not None else time.time())
    nonce = secrets.token_hex(16)
    binding_hash = canonical_hash(normalized)
    payload = {
        "v": TOKEN_VERSION,
        "binding": normalized,
        "binding_hash": binding_hash,
        "ops_hash": effective_ops,
        "issued_at": issued,
        "ttl": int(ttl_seconds),
        "nonce": nonce,
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    key = _load_or_create_key()
    signature = _sign(body, key)
    token = base64.urlsafe_b64encode(body).decode() + "." + signature
    real_now = time.time()
    _prune_operations(real_now)
    record = {
        "version": TOKEN_VERSION,
        "nonce": nonce,
        "binding": normalized,
        "binding_hash": binding_hash,
        "ops_hash": effective_ops,
        "issued_at": issued,
        "ttl": int(ttl_seconds),
        "expires_at": issued + int(ttl_seconds),
        "created_at": real_now,
        "status": "PENDING",
    }
    try:
        _write_json_atomic(_operation_path(nonce), record)
    except OSError as exc:
        # Late HIPS block the writability probe could not see: switch the
        # whole state root to the fallback and retry once; never bubble a
        # bare PermissionError, and never issue an unregistered token.
        if os.environ.get("LAYOUT_POLISH_LEASE_DIR"):
            raise ValueError(
                f"执行令牌登记失败（状态目录不可写，已拒绝签发）：{exc}") from exc
        mark_state_root_unwritable(exc)
        try:
            _write_json_atomic(_operation_path(nonce), record)
        except OSError as retry_exc:
            raise ValueError(
                "执行令牌登记失败（主状态目录与降级目录均不可写，"
                f"已拒绝签发）：{retry_exc}") from retry_exc
    return token


def _decode_token(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        body_b64, signature = str(token).rsplit(".", 1)
        body = base64.urlsafe_b64decode(body_b64.encode())
        key = _load_or_create_key()
        if not hmac.compare_digest(_sign(body, key), signature):
            return None
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict) or int(payload.get("v") or 0) != TOKEN_VERSION:
            return None
        return payload
    except Exception:
        return None


def token_binding(token: str | None) -> dict[str, Any] | None:
    """Return the signed binding of a valid v2 token (None when invalid)."""
    payload = _decode_token(token)
    if payload is None:
        return None
    binding = payload.get("binding")
    if not isinstance(binding, dict):
        return None
    if canonical_hash(binding) != str(payload.get("binding_hash") or ""):
        return None
    return dict(binding)


def verify_token(token: str | None, expected_binding: dict[str, Any],
                 *, now: float | None = None) -> tuple[bool, str]:
    """(ok, error_code). Codes: AUTHORIZATION_TOKEN_MISSING / _INVALID /
    _EXPIRED / _REPLAYED / AUTHORIZATION_STALE (binding/operation mismatch)."""
    if not token:
        return False, "AUTHORIZATION_TOKEN_MISSING"
    payload = _decode_token(token)
    if payload is None:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    current = float(now if now is not None else time.time())
    try:
        issued = int(payload.get("issued_at") or 0)
        ttl = int(payload.get("ttl") or 0)
    except (TypeError, ValueError):
        return False, "AUTHORIZATION_TOKEN_INVALID"
    if issued <= 0 or ttl <= 0 or ttl > TOKEN_TTL_SECONDS:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    if issued > current + _MAX_CLOCK_SKEW_SECONDS:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    if current > issued + ttl:
        return False, "AUTHORIZATION_TOKEN_EXPIRED"

    expected = _normalize(expected_binding)
    if not isinstance(expected, dict):
        expected = {}
    if not expected:
        return False, "AUTHORIZATION_STALE"
    expected_ops = expected.pop("ops_hash", None)
    bound = payload.get("binding")
    if not isinstance(bound, dict):
        return False, "AUTHORIZATION_TOKEN_INVALID"
    if canonical_hash(bound) != str(payload.get("binding_hash") or ""):
        return False, "AUTHORIZATION_TOKEN_INVALID"
    if bound != expected:
        return False, "AUTHORIZATION_STALE"
    token_ops = str(payload.get("ops_hash") or "")
    if expected_ops is not None and str(expected_ops) != token_ops:
        return False, "AUTHORIZATION_STALE"

    nonce = str(payload.get("nonce") or "")
    if not nonce:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    marker = _nonce_marker_path(nonce)
    if marker.is_file():
        try:
            marker_exp = json.loads(marker.read_text(encoding="utf-8")).get("expires_at")
            if marker_exp is None or float(marker_exp) >= current:
                return False, "AUTHORIZATION_TOKEN_REPLAYED"
        except (OSError, ValueError):
            return False, "AUTHORIZATION_TOKEN_REPLAYED"
    try:
        operation = json.loads(_operation_path(nonce).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "AUTHORIZATION_STALE"
    if not isinstance(operation, dict):
        return False, "AUTHORIZATION_STALE"
    if (operation.get("binding_hash") != payload.get("binding_hash")
            or str(operation.get("ops_hash") or "") != token_ops
            or operation.get("status") in ("CONSUMED", "REVOKED")
            or operation.get("consumed_at")):
        return False, "AUTHORIZATION_STALE"
    return True, ""


def token_nonce(token: str | None) -> str:
    try:
        body = base64.urlsafe_b64decode(str(token).rsplit(".", 1)[0].encode())
        return str(json.loads(body.decode("utf-8")).get("nonce") or "")
    except Exception:
        return ""
