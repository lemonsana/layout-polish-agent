"""Workspace management for Studio `.epro2` drag-and-drop imports and `.epcb2.bak` snapshots."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from layout_polish import services
from layout_polish.audit_log import AuditLog, AuditLogError, file_sha256, project_stream_key
from layout_polish.bridge.lceda_cli import detect_open_eda_sessions
from layout_polish.execution_state import ExecutionState, build_project_state_snapshot
from layout_polish.execution_token import fingerprint_paths
from layout_polish.parser.epcb2_writer import Epcb2Writer, default_backup_dir
from layout_polish.parser.eprj3_loader import invalidate_parse_cache, load_eprj3_project, load_pcb_file
from layout_polish.parser.epro2_unpacker import _safe_filename, unpack_epro2_with_manifest
from layout_polish.write_lease import LeaseBusy, LeaseExpiredUnknown, acquire_lease

DEFAULT_STUDIO_MAX_UPLOAD_BYTES = 40 * 1024 * 1024
DEFAULT_STUDIO_MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024


def get_bundle_root() -> Path:
    """Return PyInstaller `_MEIPASS` root when frozen, otherwise the repository root."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return services.REPO_ROOT


def default_samples_dirs() -> list[Path]:
    """Return existing sample directories for both source runs and frozen `.exe` bundles."""
    candidates: list[Path] = [
        get_bundle_root() / "samples",
    ]
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "samples")
    candidates.extend([services.REPO_ROOT / "samples", Path.cwd() / "samples"])
    out: list[Path] = []
    seen: set[Path] = set()
    for c in candidates:
        try:
            r = c.resolve()
        except OSError:
            continue
        if r.is_dir() and r not in seen:
            seen.add(r)
            out.append(r)
    return out


def find_studio_dist_dir() -> Path | None:
    """Locate built Studio SPA assets (frozen bundle, package `web_dist/`, or `studio/dist/`)."""
    bundle_root = get_bundle_root()
    candidates = [
        bundle_root / "layout_polish" / "studio" / "web_dist",
        Path(__file__).resolve().parent / "web_dist",
        services.REPO_ROOT / "studio" / "dist",
    ]
    for cand in candidates:
        if (cand / "index.html").is_file():
            return cand.resolve()
    return None


class StudioWorkspaceManager:
    """Manage imported `.epro2` projects and safely list/resolve `.epcb2.bak` snapshots."""

    def __init__(self, workspace_dir: str | Path | None = None) -> None:
        if workspace_dir is not None:
            self.workspace_dir = Path(workspace_dir).resolve()
        elif getattr(sys, "frozen", False):
            self.workspace_dir = (Path.home() / ".layout_polish" / "studio_workspace").resolve()
        else:
            self.workspace_dir = (services.REPO_ROOT / ".layout_polish_studio_workspace").resolve()

    def import_epro2_base64(
        self,
        filename: str,
        content_base64: str,
        *,
        project_name: str | None = None,
        sanitize: bool = True,
        sanitize_tier: str = "local",
        max_bytes: int = DEFAULT_STUDIO_MAX_UPLOAD_BYTES,
        max_uncompressed_bytes: int = DEFAULT_STUDIO_MAX_UNCOMPRESSED_BYTES,
    ) -> dict[str, Any]:
        """Validate, unpack a base64 `.epro2` archive into the Studio workspace, and return project metadata."""
        raw_b64 = (content_base64 or "").strip()
        if not raw_b64:
            raise ValueError("上传的 .epro2 内容为空")
        if "," in raw_b64[:128] and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1].strip()

        try:
            archive_bytes = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f".epro2 Base64 解码失败：{exc}") from exc

        if len(archive_bytes) > max_bytes:
            raise ValueError(f".epro2 文件过大（{len(archive_bytes)} > {max_bytes} 字节）")

        stem = Path(filename or "board.epro2").stem or "board"
        safe_name = _safe_filename(project_name or stem, "ImportedBoard")

        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = (self.workspace_dir / f"{safe_name}_{stamp}").resolve()
        suffix = 1
        while target_dir.exists():
            target_dir = (self.workspace_dir / f"{safe_name}_{stamp}_{suffix}").resolve()
            suffix += 1

        with tempfile.TemporaryDirectory(prefix="lp_studio_import_") as tmp:
            tmp_epro2 = Path(tmp) / f"{safe_name}.epro2"
            tmp_epro2.write_bytes(archive_bytes)
            if not zipfile.is_zipfile(tmp_epro2):
                raise ValueError("上传文件不是有效的 .epro2 ZIP 归档")
            with zipfile.ZipFile(tmp_epro2, "r") as zf:
                total_uncompressed = 0
                epru_count = 0
                for info in zf.infolist():
                    norm = info.filename.replace("\\", "/")
                    if norm.startswith("/") or ".." in Path(norm).parts:
                        raise ValueError(f"检测到非法归档路径：{info.filename}")
                    total_uncompressed += max(0, int(info.file_size))
                    if total_uncompressed > max_uncompressed_bytes:
                        raise ValueError("归档解压体积超过安全上限，疑似 ZIP 炸弹")
                    if norm.lower().endswith(".epru"):
                        epru_count += 1
                if epru_count == 0:
                    raise ValueError("归档中未包含 .epru 工程日志文档")

            manifest_path, san_manifest = unpack_epro2_with_manifest(
                tmp_epro2,
                target_dir,
                project_name=safe_name,
                sanitize=sanitize,
                sanitize_tier=sanitize_tier,
            )

        proj = load_eprj3_project(manifest_path)
        entry = services._project_entry(manifest_path, "imported")
        return {
            "project": entry,
            "unpack": {
                "project_name": proj.name,
                "manifest": str(manifest_path.resolve()),
                "output_dir": str(target_dir),
                "pcb_count": len(proj.pcbs),
                "schematic_count": len(proj.schematics),
                "sanitized": bool(sanitize),
                "sanitization": san_manifest,
            },
        }

    def _collect_snapshot_paths(self, project_path: str | Path) -> list[Path]:
        raw = Path(project_path)
        if not raw.exists():
            return []

        dirs_to_scan: list[Path] = []
        if raw.is_file() and raw.name.lower().endswith(".epcb2"):
            dirs_to_scan.append(default_backup_dir(raw))
            dirs_to_scan.append(raw.parent)
        else:
            try:
                proj = load_eprj3_project(raw)
                proj_root = proj.manifest_path.parent
                dirs_to_scan.append(proj_root / ".layout_polish_backups")
                dirs_to_scan.append(proj_root / "pcb" / ".layout_polish_backups")
                dirs_to_scan.append(proj_root / "pcb")
                for pcb in proj.pcbs:
                    dirs_to_scan.append(default_backup_dir(pcb.pcb_path))
            except Exception:
                base = raw if raw.is_dir() else raw.parent
                dirs_to_scan.extend(
                    [base / ".layout_polish_backups", base / "pcb" / ".layout_polish_backups", base / "pcb"]
                )

        seen: set[Path] = set()
        found: list[Path] = []
        for d in dirs_to_scan:
            if not d.is_dir():
                continue
            for item in d.glob("*.epcb2.bak"):
                resolved = item.resolve()
                if resolved not in seen and resolved.is_file():
                    seen.add(resolved)
                    found.append(resolved)

        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return found

    def list_snapshots(self, project_path: str | Path) -> list[dict[str, Any]]:
        """List newest-first `.epcb2.bak` snapshot backups belonging to `project_path`."""
        items: list[dict[str, Any]] = []
        for p in self._collect_snapshot_paths(project_path):
            st = p.stat()
            dt = datetime.fromtimestamp(st.st_mtime)
            items.append(
                {
                    "id": p.name,
                    "label": f"{p.name} ({dt.strftime('%m-%d %H:%M:%S')})",
                    "path": str(p),
                    "pcb_name": p.name.split("_")[0] if "_" in p.name else p.stem,
                    "size_bytes": int(st.st_size),
                    "mtime": round(st.st_mtime, 3),
                    "mtime_iso": dt.isoformat(timespec="seconds"),
                }
            )
        return items

    def resolve_snapshot(self, project_path: str | Path, snapshot_ref: str) -> Path:
        """Strictly resolve `snapshot_ref` (id or full path) only if it belongs to `project_path`."""
        ref = (snapshot_ref or "").strip()
        if not ref:
            raise ValueError("快照标识为空")
        candidates = self._collect_snapshot_paths(project_path)
        for p in candidates:
            if p.name == ref or str(p) == ref:
                return p
        try:
            ref_resolved = Path(ref).resolve()
            for p in candidates:
                if p == ref_resolved:
                    return p
        except OSError:
            pass
        raise FileNotFoundError(f"未找到属于当前工程的快照备份：{snapshot_ref}")

    @staticmethod
    def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @staticmethod
    def _match_target_pcb_for_snapshot(project_path: str | Path, snap_path: Path) -> Path:
        raw = Path(project_path)
        if raw.is_file() and raw.name.lower().endswith(".epcb2"):
            return raw.resolve()
        proj = load_eprj3_project(raw)
        if not proj.pcbs:
            raise FileNotFoundError("工程中未找到可恢复的 .epcb2 文件")
        snap_name = snap_path.name
        matched = [
            pcb.pcb_path
            for pcb in proj.pcbs
            if snap_name.startswith(f"{pcb.pcb_path.stem}_")
            or snap_name.startswith(f"{pcb.pcb_path.stem}.epcb2")
        ]
        if matched:
            matched.sort(key=lambda p: len(p.stem), reverse=True)
            return matched[0].resolve()
        if len(proj.pcbs) == 1:
            return proj.pcbs[0].pcb_path.resolve()
        raise ValueError(f"快照 {snap_name} 无法唯一匹配多板工程中的目标 PCB，已拒绝恢复")

    @staticmethod
    def _matches_expected_fingerprint(
        project_path: str | Path, target_pcb_path: Path, expected_fingerprint: str | None
    ) -> tuple[bool, str]:
        current_fp = fingerprint_paths([target_pcb_path])
        exp = (expected_fingerprint or "").strip()
        if not exp or exp == current_fp:
            return True, current_fp
        raw = Path(project_path)
        if not (raw.is_file() and raw.name.lower().endswith(".epcb2")):
            try:
                proj = load_eprj3_project(raw)
                if len(proj.pcbs) > 1 and exp == fingerprint_paths([p.pcb_path for p in proj.pcbs]):
                    return True, current_fp
            except Exception:
                pass
        return False, current_fp

    def restore_snapshot(
        self,
        project_path: str | Path,
        snapshot_ref: str,
        *,
        lceda_bin: str | None = None,
        audit_log: AuditLog | None = None,
        allow_active_session: bool = False,
        entrypoint: str = "studio",
        request_id: str | None = None,
        expected_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Safely restore a validated ``.epcb2.bak`` snapshot over the matching board.

        Enforces:
        1. Strict snapshot ownership inside ``project_path``.
        2. Format & parser validation of the snapshot before touching disk.
        3. Optional ``expected_fingerprint`` baseline verification + cross-process ``WriteLease``.
        4. Active JLCEDA Pro session block unless ``allow_active_session=True``.
        5. Pre-restore secondary safety backup (``*_prerestore_*.epcb2.bak``) + cache invalidation.
        6. Fail-closed ``AuditLog`` event with rollback if audit persistence fails.
        """
        snap_path = self.resolve_snapshot(project_path, snapshot_ref)
        target_pcb_path = self._match_target_pcb_for_snapshot(project_path, snap_path)
        if not target_pcb_path.is_file():
            raise FileNotFoundError(f"目标板卡文件不存在：{target_pcb_path}")

        try:
            Epcb2Writer(snap_path)
            load_pcb_file(snap_path)
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "INVALID_SNAPSHOT_FORMAT",
                "error": f"快照文件格式或内容校验失败，已终止恢复：{exc}",
                "snapshot_id": snap_path.name,
                "target_pcb": str(target_pcb_path),
            }

        fp_ok, current_fp = self._matches_expected_fingerprint(project_path, target_pcb_path, expected_fingerprint)
        if not fp_ok:
            return {
                "ok": False,
                "error_code": "PCB_CHANGED",
                "error": "未改盘：工程 PCB 指纹已变化，与预期基线不一致，请刷新工程现况后重试。",
                "expected_fingerprint": str(expected_fingerprint or "").strip(),
                "current_fingerprint": current_fp,
                "snapshot_id": snap_path.name,
                "target_pcb": str(target_pcb_path),
            }

        try:
            lease = acquire_lease(str(target_pcb_path.resolve()), holder=f"{entrypoint}-restore")
        except LeaseBusy as exc:
            return {
                "ok": False,
                "error_code": "WRITE_LEASE_BUSY",
                "error": "同一工程已有写事务在其他进程执行，未改盘；请等待其完成",
                "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
                "snapshot_id": snap_path.name,
                "target_pcb": str(target_pcb_path),
            }
        except LeaseExpiredUnknown as exc:
            return {
                "ok": False,
                "error_code": "WRITE_LEASE_EXPIRED_STATE_UNKNOWN",
                "error": "写租约已过期，持有者可能在写盘中途崩溃；拒绝自动接管，请先核对工程状态（reconcile）后再重试",
                "reconcile_required": True,
                "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
                "snapshot_id": snap_path.name,
                "target_pcb": str(target_pcb_path),
            }
        except OSError as exc:
            return {
                "ok": False,
                "error_code": "WRITE_LEASE_UNAVAILABLE",
                "error": f"写租约不可用，未改盘：{exc}",
                "snapshot_id": snap_path.name,
                "target_pcb": str(target_pcb_path),
            }

        try:
            fp_ok, current_fp = self._matches_expected_fingerprint(project_path, target_pcb_path, expected_fingerprint)
            if not fp_ok:
                return {
                    "ok": False,
                    "error_code": "PCB_CHANGED",
                    "error": "未改盘：工程 PCB 指纹在获取写租约期间已变化，请刷新后再恢复。",
                    "expected_fingerprint": str(expected_fingerprint or "").strip(),
                    "current_fingerprint": current_fp,
                    "snapshot_id": snap_path.name,
                    "target_pcb": str(target_pcb_path),
                }

            sessions: list[dict[str, Any]] = []
            seen_pids: set[Any] = set()
            for probe in (target_pcb_path, Path(project_path)):
                for sess in detect_open_eda_sessions(probe, lceda_bin=lceda_bin):
                    pid = sess.get("pid") if isinstance(sess, dict) else repr(sess)
                    if pid not in seen_pids:
                        seen_pids.add(pid)
                        sessions.append(sess if isinstance(sess, dict) else {"raw": str(sess)})
            if sessions and not allow_active_session:
                return {
                    "ok": False,
                    "error_code": "ACTIVE_EDA_SESSION",
                    "error": "检测到目标工程正在嘉立创 EDA 中打开：请先关闭当前 EDA 工程后再恢复快照，以免内存旧状态覆盖或冲突。",
                    "active_sessions": sessions,
                    "snapshot_id": snap_path.name,
                    "target_pcb": str(target_pcb_path),
                }

            before_bytes = target_pcb_path.read_bytes()
            snap_bytes = snap_path.read_bytes()
            sha_before = hashlib.sha256(before_bytes).hexdigest()
            sha_after = hashlib.sha256(snap_bytes).hexdigest()

            backup_dir = default_backup_dir(target_pcb_path)
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            safety_path = (backup_dir / f"{target_pcb_path.stem}_prerestore_{stamp}.epcb2.bak").resolve()
            self._atomic_write_bytes(safety_path, before_bytes)

            try:
                self._atomic_write_bytes(target_pcb_path, snap_bytes)
                invalidate_parse_cache(target_pcb_path)
                load_pcb_file(target_pcb_path)
            except Exception as exc:
                try:
                    self._atomic_write_bytes(target_pcb_path, before_bytes)
                    invalidate_parse_cache(target_pcb_path)
                except OSError:
                    pass
                return {
                    "ok": False,
                    "error_code": "RESTORE_VALIDATION_FAILED",
                    "error": f"恢复后板卡校验失败，已自动回滚：{exc}",
                    "snapshot_id": snap_path.name,
                    "pre_restore_backup": safety_path.name,
                }

            after_fp = fingerprint_paths([target_pcb_path])
            if audit_log is not None:
                try:
                    audit_log.append(
                        {
                            "event_type": "snapshot_restored",
                            "entrypoint": entrypoint,
                            "request_id": request_id or uuid.uuid4().hex,
                            "command": "snapshot-restore",
                            "project_fingerprint": after_fp,
                            "project_stream": project_stream_key([target_pcb_path]),
                            "snapshot_id": snap_path.name,
                            "snapshot_sha256": sha_after,
                            "pre_restore_backup": safety_path.name,
                            "pre_restore_sha256": sha_before,
                            "target_pcb": target_pcb_path.name,
                            "file_sha256_before": sha_before,
                            "file_sha256_after": file_sha256(target_pcb_path),
                            "active_session_bypass": bool(sessions and allow_active_session),
                            "status": "RESTORED_VERIFIED",
                        }
                    )
                except AuditLogError as exc:
                    try:
                        self._atomic_write_bytes(target_pcb_path, before_bytes)
                        invalidate_parse_cache(target_pcb_path)
                    except OSError:
                        pass
                    return {
                        "ok": False,
                        "error_code": "AUDIT_LOG_UNAVAILABLE",
                        "error": f"审计日志不可写，已回滚恢复操作：{exc}",
                        "snapshot_id": snap_path.name,
                        "pre_restore_backup": safety_path.name,
                    }

            state_snap = build_project_state_snapshot(
                pcb_paths=[target_pcb_path],
                board_title=target_pcb_path.stem,
                entrypoint=entrypoint,
                baseline_fingerprint=current_fp,
                last_snapshot_path=str(safety_path),
                raw_state="RESTORED_VERIFIED",
                ok=True,
                audit_log=audit_log,
            )
            return {
                "ok": True,
                "status": "RESTORED_VERIFIED",
                "canonical_state": ExecutionState.APPLIED_VERIFIED.value,
                "snapshot_id": snap_path.name,
                "target_pcb": target_pcb_path.name,
                "target_pcb_path": str(target_pcb_path),
                "pre_restore_backup": safety_path.name,
                "pre_restore_backup_path": str(safety_path),
                "sha256_before": sha_before,
                "sha256_after": sha_after,
                "current_fingerprint": after_fp,
                "changed": sha_before != sha_after,
                "state_snapshot": state_snap.to_dict(),
                "warnings": (
                    ["已在存在打开的 EDA 会话警告下继续恢复；请在 EDA 中关闭并重新打开工程以加载磁盘内容。"]
                    if sessions
                    else []
                ),
            }
        finally:
            lease.release()
