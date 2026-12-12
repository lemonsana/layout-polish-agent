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
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable

MANIFEST_PATH = Path(__file__).with_name("examples_manifest.json")
STATE_FILENAME = ".layoutpolish-example.json"
CONFIG_DIR_VAR = "LAYOUT_POLISH_CONFIG_DIR"  # same trusted dir as llm_client
USER_AGENT = "LayoutPolish/examples-fetch (project: lemonsana/layout-polish-agent)"
HTTP_TIMEOUT_S = 120
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_FILES = 10000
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


def default_cache_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_VAR, "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".layout_polish"
    return base / "examples"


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


def _status_of(entry: dict[str, Any], cache_dir: Path) -> dict[str, Any]:
    board_dir = cache_dir / entry["slug"]
    state = _read_state(board_dir)
    if state is None:
        status = "partial" if board_dir.exists() else "not_downloaded"
        return {"status": status, "path": str(board_dir), "state": None}
    matches = (
        state.get("pinned_commit") == entry["pinned_commit"]
        and state.get("archive_sha256") == entry["archive_sha256"]
    )
    return {
        "status": "downloaded" if matches else "stale",
        "path": str(board_dir),
        "state": state,
    }


def list_examples(
    cache_dir: str | Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline list/status: bundled three + 29 downloadable. No network."""
    manifest = manifest or load_manifest()
    cache = Path(cache_dir) if cache_dir else default_cache_dir()
    downloadable = []
    for entry in manifest["downloadable"]:
        item = dict(entry)
        item.update(_status_of(entry, cache))
        downloadable.append(item)
    return {
        "ok": True,
        "cache_dir": str(cache),
        "bundled": list(manifest.get("bundled", [])),
        "downloadable": downloadable,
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
    return "/".join(parts[1:])


def _extract(
    archive_path: Path, entry: dict[str, Any], staging: Path
) -> dict[str, Any]:
    include = list(entry.get("include") or [])
    exclude = list(entry.get("exclude") or [])
    kept = 0
    kept_bytes = 0
    skipped = 0
    with zipfile.ZipFile(archive_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_rel(info.filename)
            if rel is None:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档含不安全路径：{info.filename}")
            if include and not _matches(rel, include):
                skipped += 1
                continue
            if _matches(rel, exclude):
                skipped += 1
                continue
            # Reject symlinks (unix file type 0o120000 in external_attr).
            # Checked only for kept files: excluded subtrees (e.g.
            # Glasgow docs/) may legitimately contain symlinks and are
            # never extracted.
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ExampleFetchError(
                    "unsafe_archive", f"归档含符号链接：{info.filename}")
            kept += 1
            kept_bytes += info.file_size
            if kept > MAX_EXTRACTED_FILES or kept_bytes > MAX_EXTRACTED_BYTES:
                raise ExampleFetchError(
                    "archive_too_large", "解压规模超出安全上限，已中止")
            target = staging / rel
            if not str(target.resolve()).startswith(str(staging.resolve())):
                raise ExampleFetchError(
                    "unsafe_archive", f"解压路径逃逸：{info.filename}")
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
    cache = Path(cache_dir) if cache_dir else default_cache_dir()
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
