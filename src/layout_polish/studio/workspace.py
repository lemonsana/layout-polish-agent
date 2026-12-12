"""Workspace management for Studio `.epro2` drag-and-drop imports and `.epcb2.bak` snapshots."""

from __future__ import annotations

import base64
import binascii
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from layout_polish import services
from layout_polish.parser.epcb2_writer import default_backup_dir
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.parser.epro2_unpacker import _safe_filename, unpack_epro2_with_manifest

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
