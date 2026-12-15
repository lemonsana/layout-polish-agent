"""Opt-in downloadable third-party example boards.

Policy (user decision 2026-12-11, extended 2026-12-13): all 29 third-party
boards (4L x10, 6L x10, 8L x9; every archive download-verified, layer
count read directly from the .kicad_pcb stackup/layers section)
are opt-in downloads, default NOT downloaded; only the author's own
three drawn boards ship bundled (``samples/``).  Fetching is always an
explicit user action -- never automatic, never on startup -- matching
the Batch D outbound discipline.  Downloads go to a per-user cache
(``~/.layout_polish/examples/<slug>/``), are verified against the
manifest SHA-256 before anything is extracted, are extracted with
zip-slip protection under per-board include/exclude rules, and are
never executed: the files are inert design data the audit engine reads.

The manifest (``examples_manifest.json``, package data) pins each
board's upstream commit, archive URL, expected SHA-256/size, license,
attribution, and extraction subtree.  Third-party boards retain their
own licenses; the repository MIT license does not cover them.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable

from layout_polish.path_policy import (
    PathPolicyError,
    child_path,
    validate_relative_parts,
)

MANIFEST_PATH = Path(__file__).with_name("examples_manifest.json")
STATE_FILENAME = ".layoutpolish-example.json"
CONFIG_DIR_VAR = "LAYOUT_POLISH_CONFIG_DIR"  # same trusted dir as llm_client
USER_AGENT = "LayoutPolish/examples-fetch (project: lemonsana/layout-polish-agent)"
HTTP_TIMEOUT_S = 120
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_FILES = 10000
MAX_COMPRESSION_RATIO = 200.0
PERMISSIVE_LICENSES = frozenset(
    {"MIT", "Apache-2.0", "Apache-2.0 OR 0BSD", "Apache-2.0 OR MIT",
     "MIT (modified, logo-preservation condition)", "0BSD",
     "BSD-3-Clause", "CC-BY-4.0", "CERN-OHL-P-2.0"}
)

# opener(url) -> binary stream; injectable for offline tests.
Opener = Callable[[str], BinaryIO]


class ExampleFetchError(ValueError):
    """Structured fetch failure; ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _config_base_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_VAR, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".layout_polish"


def default_cache_dir() -> Path:
    return _config_base_dir() / "examples"


def examples_storage_config_path() -> Path:
    return _config_base_dir() / "examples-storage.json"


def configured_cache_dir() -> Path | None:
    """User-selected examples storage folder, if one was saved."""
    path = examples_storage_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = str(data.get("cache_dir") or "").strip() if isinstance(data, dict) else ""
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else None


def effective_cache_dir(cache_dir: str | Path | None = None) -> Path:
    if cache_dir:
        return Path(cache_dir).expanduser()
    return configured_cache_dir() or default_cache_dir()


def load_manifest(path: str | Path | None = None) -> dict[str, Any]:
    manifest_path = Path(path) if path else MANIFEST_PATH
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    _validate_manifest(data)
    return data


def _validate_manifest(data: dict[str, Any]) -> None:
    downloadable = data.get("downloadable")
    if not isinstance(downloadable, list) or len(downloadable) != 29:
        raise ExampleFetchError("manifest_invalid", "manifest downloadable 必须恰好 29 块")
    layers = sorted(int(entry["layers"]) for entry in downloadable)
    if layers != [4] * 10 + [6] * 10 + [8] * 9:
        raise ExampleFetchError(
            "manifest_invalid", f"层数分布应为 4Lx10/6Lx10/8Lx9，实际 {layers}")
    slugs: set[str] = set()
    for entry in downloadable:
        slug = str(entry["slug"])
        if slug in slugs or "/" in slug or slug in (".", ".."):
            raise ExampleFetchError("manifest_invalid", f"slug 非法或重复：{slug}")
        slugs.add(slug)
        if entry["license"] not in PERMISSIVE_LICENSES:
            raise ExampleFetchError(
                "manifest_invalid", f"{slug} 许可 {entry['license']} 非宽松许可")
        if entry.get("default_download") is not False:
            raise ExampleFetchError(
                "manifest_invalid", f"{slug} 必须 default_download=false")
        sha = str(entry["archive_sha256"])
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ExampleFetchError("manifest_invalid", f"{slug} archive_sha256 非法")
        if not str(entry["archive_url"]).startswith("https://"):
            raise ExampleFetchError("manifest_invalid", f"{slug} archive_url 必须 https")
        pinned = str(entry["pinned_commit"])
        if len(pinned) != 40 or any(c not in "0123456789abcdef" for c in pinned):
            raise ExampleFetchError("manifest_invalid", f"{slug} pinned_commit 非法")
        if int(entry["archive_bytes"]) <= 0 or int(entry["extracted_bytes"]) <= 0:
            raise ExampleFetchError("manifest_invalid", f"{slug} 体积必须为正")
        if entry.get("engine_parse") not in ("ok", "failed", "pending"):
            raise ExampleFetchError(
                "manifest_invalid", f"{slug} engine_parse 非法：{entry.get('engine_parse')}")


def _entry(manifest: dict[str, Any], slug: str) -> dict[str, Any]:
    for entry in manifest["downloadable"]:
        if entry["slug"] == slug:
            return entry
    raise ExampleFetchError("unknown_example", f"未知示例板：{slug}")


def _read_state(board_dir: Path) -> dict[str, Any] | None:
    state_path = board_dir / STATE_FILENAME
    if not state_path.is_file():
        return None
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def find_example_design_file(board_dir: str | Path) -> Path | None:
    """Largest KiCad PCB file inside a downloaded example directory."""
    root = Path(board_dir)
    if not root.is_dir():
        return None
    candidates = [p for p in root.rglob("*.kicad_pcb") if p.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_size, str(p).lower()))


def _status_of(entry: dict[str, Any], cache_dir: Path) -> dict[str, Any]:
    board_dir = cache_dir / entry["slug"]
    state = _read_state(board_dir)
    design_file = find_example_design_file(board_dir)
    if state is None:
        status = "partial" if board_dir.exists() else "not_downloaded"
        return {
            "status": status,
            "path": str(board_dir),
            "design_file": str(design_file) if design_file else None,
            "state": None,
        }
    matches = (
        state.get("pinned_commit") == entry["pinned_commit"]
        and state.get("archive_sha256") == entry["archive_sha256"]
    )
    return {
        "status": "downloaded" if matches else "stale",
        "path": str(board_dir),
        "design_file": str(design_file) if design_file else None,
        "state": state,
    }


def list_examples(
    cache_dir: str | Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline list/status: bundled three + 29 downloadable. No network."""
    manifest = manifest or load_manifest()
    cache = effective_cache_dir(cache_dir)
    downloadable = []
    for entry in manifest["downloadable"]:
        item = dict(entry)
        item.update(_status_of(entry, cache))
        downloadable.append(item)
    configured = configured_cache_dir()
    return {
        "ok": True,
        "cache_dir": str(cache),
        "storage": {
            "cache_dir": str(cache),
            "default_cache_dir": str(default_cache_dir()),
            "configured": bool(configured and cache == configured),
            "config_path": str(examples_storage_config_path()),
        },
        "bundled": list(manifest.get("bundled", [])),
        "downloadable": downloadable,
    }


def example_activation(
    slug: str,
    cache_dir: str | Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a downloaded example to the KiCad file Studio should open."""
    manifest = manifest or load_manifest()
    entry = _entry(manifest, slug)
    cache = effective_cache_dir(cache_dir)
    status = _status_of(entry, cache)
    if status["status"] != "downloaded":
        raise ExampleFetchError(
            "not_downloaded",
            f"示例板「{entry['name']}」尚未下载，不能启用（当前状态：{status['status']}）",
        )
    design_file = status.get("design_file")
    if not design_file:
        raise ExampleFetchError(
            "design_file_missing",
            f"示例板「{entry['name']}」已下载，但存放目录中没有找到 .kicad_pcb 文件：{status['path']}",
        )
    return {
        "ok": True,
        "slug": slug,
        "name": entry["name"],
        "layers": entry["layers"],
        "license": entry["license"],
        "attribution": entry["attribution"],
        "cache_dir": str(cache),
        "path": status["path"],
        "design_file": design_file,
        "project_ref": f"example:{slug}",
        "read_only": True,
        "state": status.get("state"),
    }


def _probe_writable_dir(path: Path) -> None:
    probe = path / f".layoutpolish-write-test-{os.getpid()}-{uuid.uuid4().hex}.tmp"
    fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, b"ok")
    finally:
        os.close(fd)
        probe.unlink(missing_ok=True)


def set_examples_cache_dir(
    new_cache_dir: str | Path,
    *,
    current_cache_dir: str | Path | None = None,
    migrate_existing: bool = True,
    manifest: dict[str, Any] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Switch examples storage folder, optionally copying downloaded boards.

    Existing boards are copied, never moved/deleted, so changing the
    folder cannot destroy the previous cache.  A destination board that
    already exists is left untouched and reported as skipped.
    """
    raw = str(new_cache_dir or "").strip().strip('"')
    if not raw:
        raise ExampleFetchError("storage_path_required", "请选择示例板存放文件夹")
    target = Path(raw).expanduser()
    if not target.is_absolute():
        raise ExampleFetchError(
            "storage_path_not_absolute", f"示例板存放位置必须是绝对路径：{raw}")
    try:
        target.mkdir(parents=True, exist_ok=True)
        _probe_writable_dir(target)
    except OSError as exc:
        raise ExampleFetchError(
            "storage_not_writable", f"示例板存放文件夹不可写：{target}（{exc}）") from exc

    manifest = manifest or load_manifest()
    previous = effective_cache_dir(current_cache_dir)
    migrated: list[str] = []
    skipped: list[str] = []
    if migrate_existing and previous.resolve() != target.resolve():
        for entry in manifest["downloadable"]:
            slug = str(entry["slug"])
            src = previous / slug
            dst = target / slug
            if not (src / STATE_FILENAME).is_file():
                continue
            if dst.exists():
                skipped.append(slug)
                continue
            try:
                shutil.copytree(src, dst)
            except OSError as exc:
                shutil.rmtree(dst, ignore_errors=True)
                raise ExampleFetchError(
                    "storage_migration_failed",
                    f"复制已下载示例板「{entry['name']}」到新文件夹失败，未切换存放位置：{exc}",
                ) from exc
            migrated.append(slug)

    if persist:
        config_path = examples_storage_config_path()
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = config_path.with_name(
                f".{config_path.name}.{os.getpid()}-{uuid.uuid4().hex}.tmp")
            tmp.write_text(
                json.dumps({"cache_dir": str(target)}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n")
            os.replace(tmp, config_path)
        except OSError as exc:
            raise ExampleFetchError(
                "storage_config_failed", f"保存示例板存放位置失败：{exc}") from exc

    return {
        "ok": True,
        "cache_dir": str(target),
        "previous_cache_dir": str(previous),
        "migrated": migrated,
        "skipped": skipped,
        "persisted": persist,
    }


def _matches(rel: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/") and rel.startswith(pattern):
            return True
        if "*" in pattern and fnmatch.fnmatch(rel, pattern):
            return True
        if rel == pattern:
            return True
    return False


def _safe_rel(name: str) -> str | None:
    """Archive member -> repo-relative path, or None if unsafe.

    Strips the single top-level archive root (``<repo>-<sha>/``).
    Rejects absolute paths, drive letters, and ``..`` traversal.
    """
    normalized = name.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if normalized.startswith("/") or (len(parts[0]) == 2 and parts[0][1] == ":"):
        return None
    if len(parts) < 2:  # top-level root entry itself
        return None
    try:
        return "/".join(validate_relative_parts("/".join(parts[1:])))
    except PathPolicyError:
        return None


def _extract(
    archive_path: Path, entry: dict[str, Any], staging: Path
) -> dict[str, Any]:
    include = list(entry.get("include") or [])
    exclude = list(entry.get("exclude") or [])
    kept = 0
    kept_bytes = 0
    skipped = 0
    with zipfile.ZipFile(archive_path) as zf:
        seen: set[str] = set()
        for info in zf.infolist():
            if info.is_dir():
                try:
                    validate_relative_parts(info.filename.rstrip("/\\"))
                except PathPolicyError as exc:
                    raise ExampleFetchError(
                        "unsafe_archive",
                        f"归档含不安全目录路径：{info.filename}") from exc
                continue
            if info.flag_bits & 0x1:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档禁止加密条目：{info.filename}")
            rel = _safe_rel(info.filename)
            if rel is None:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档含不安全路径：{info.filename}")
            key = rel.lower()
            if key in seen:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档含重复路径：{info.filename}")
            seen.add(key)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档含符号链接：{info.filename}")
            if include and not _matches(rel, include):
                skipped += 1
                continue
            if _matches(rel, exclude):
                skipped += 1
                continue
            kept += 1
            kept_bytes += info.file_size
            if kept > MAX_EXTRACTED_FILES or kept_bytes > MAX_EXTRACTED_BYTES:
                raise ExampleFetchError(
                    "archive_too_large", "解压规模超出安全上限，已中止")
            ratio = (
                info.file_size / info.compress_size
                if info.compress_size > 0
                else (float("inf") if info.file_size else 0.0)
            )
            if ratio > MAX_COMPRESSION_RATIO:
                raise ExampleFetchError(
                    "archive_too_large", "归档压缩比超出安全上限，已中止")
            try:
                target = child_path(staging, rel)
            except PathPolicyError as exc:
                raise ExampleFetchError(
                    "unsafe_archive", f"解压路径逃逸：{info.filename}") from exc
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    if kept == 0:
        raise ExampleFetchError(
            "empty_extraction", "include 规则未匹配任何文件，拒绝空示例")
    return {"files": kept, "bytes": kept_bytes, "skipped": skipped}


def _default_opener(url: str) -> BinaryIO:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S)  # noqa: S310


def fetch_example(
    slug: str,
    cache_dir: str | Path | None = None,
    manifest: dict[str, Any] | None = None,
    opener: Opener | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Download + verify + extract one example. Explicit action only.

    The caller (CLI/Studio) shows license/attribution/size and obtains
    user confirmation before calling.  Hash mismatch or network failure
    deletes the partial download and raises; nothing is half-installed.
    """
    manifest = manifest or load_manifest()
    entry = _entry(manifest, slug)
    cache = effective_cache_dir(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    board_dir = cache / slug

    current = _status_of(entry, cache)
    if current["status"] == "downloaded" and not force:
        return {"ok": True, "slug": slug, "status": "already_downloaded",
                "path": str(board_dir), "state": current["state"]}

    expected_sha = str(entry["archive_sha256"])
    expected_bytes = int(entry["archive_bytes"])
    size_cap = expected_bytes + 1024 * 1024
    open_url = opener or _default_opener

    tmp_archive: Path | None = None
    staging: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=cache, prefix=f".{slug}-", suffix=".zip.part", delete=False
        ) as tmp:
            tmp_archive = Path(tmp.name)
            digest = hashlib.sha256()
            received = 0
            try:
                with open_url(str(entry["archive_url"])) as stream:
                    while True:
                        chunk = stream.read(1024 * 256)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > size_cap:
                            raise ExampleFetchError(
                                "archive_too_large",
                                f"下载体积超出清单预期（>{size_cap} 字节），已中止")
                        digest.update(chunk)
                        tmp.write(chunk)
            except ExampleFetchError:
                raise
            except (urllib.error.URLError, OSError) as exc:
                raise ExampleFetchError(
                    "download_failed", f"下载失败：{exc}") from exc
        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha:
            raise ExampleFetchError(
                "hash_mismatch",
                f"SHA-256 不匹配：清单 {expected_sha}，实际 {actual_sha}；"
                "已删除下载内容，未安装任何文件")

        staging = Path(tempfile.mkdtemp(dir=cache, prefix=f".{slug}-staging-"))
        extracted = _extract(tmp_archive, entry, staging)
        state = {
            "slug": slug,
            "pinned_commit": entry["pinned_commit"],
            "archive_sha256": expected_sha,
            "archive_bytes": received,
            "license": entry["license"],
            "attribution": entry["attribution"],
            "source_url": entry["source_url"],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "extracted": extracted,
        }
        (staging / STATE_FILENAME).write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8", newline="\n")

        # Atomic-ish swap: move any previous copy aside, rename staging
        # into place, then delete the old copy.
        old_dir: Path | None = None
        if board_dir.exists():
            old_dir = Path(tempfile.mkdtemp(dir=cache, prefix=f".{slug}-old-"))
            old_dir.rmdir()
            board_dir.rename(old_dir)
        try:
            staging.rename(board_dir)
            staging = None
        except OSError:
            if old_dir is not None and old_dir.exists() and not board_dir.exists():
                old_dir.rename(board_dir)
                old_dir = None
            raise
        if old_dir is not None:
            shutil.rmtree(old_dir, ignore_errors=True)
        return {"ok": True, "slug": slug, "status": "downloaded",
                "path": str(board_dir), "state": state}
    finally:
        if tmp_archive is not None:
            tmp_archive.unlink(missing_ok=True)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
