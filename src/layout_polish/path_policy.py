"""Central filesystem / archive path policy for all untrusted names.

Every archive entry or user-supplied relative name that becomes a path goes
through :func:`validate_relative_parts` and :func:`child_path`.  The policy
rejects traversal, absolute paths, Windows reserved device names, trailing
dots/spaces, invalid characters, and symlinks anywhere under the target
root.  Archive inspection bounds entry count, per-file size, total expanded
size and compression ratio to make zip-bomb style inputs fail closed.
"""

from __future__ import annotations

import os
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_NAME_LEN = 180


class PathPolicyError(ValueError):
    """Raised when a path/name violates the project path policy."""


@dataclass(frozen=True)
class ArchiveLimits:
    """Hard limits applied before reading an untrusted archive."""

    max_entries: int = 4096
    max_single_bytes: int = 64 * 1024 * 1024
    max_total_bytes: int = 256 * 1024 * 1024
    max_compression_ratio: float = 200.0

    def to_dict(self) -> dict[str, float | int]:
        return {
            "max_entries": self.max_entries,
            "max_single_bytes": self.max_single_bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_compression_ratio": self.max_compression_ratio,
        }


def _check_component(part: str) -> str:
    if not part or part in (".", ".."):
        raise PathPolicyError(f"非法路径片段: {part!r}")
    if "\x00" in part:
        raise PathPolicyError(f"路径包含 NUL 字符: {part!r}")
    if _INVALID_CHARS_RE.search(part):
        raise PathPolicyError(f"路径包含非法字符: {part!r}")
    if part.endswith(" ") or part.endswith("."):
        raise PathPolicyError(f"路径片段不能以空格或点结尾: {part!r}")
    stem = part.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        raise PathPolicyError(f"Windows 保留名称不允许使用: {part!r}")
    if len(part) > _MAX_NAME_LEN:
        raise PathPolicyError(f"路径片段过长: {len(part)} 字符")
    return part


def validate_relative_parts(name: str, *, allowed_separators: str = "/\\") -> tuple[str, ...]:
    """Validate a relative archive/user name and return normalized components.

    Both ``/`` and ``\\`` are treated as separators so a Windows-style archive
    cannot smuggle a traversal past a POSIX-only check.
    """
    if not isinstance(name, str) or not name.strip():
        raise PathPolicyError("路径为空")
    text = name.replace("\\", "/") if "\\" in allowed_separators else name
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise PathPolicyError(f"禁止绝对路径: {name!r}")
    raw_parts = text.split("/")
    if not raw_parts:
        raise PathPolicyError(f"路径为空: {name!r}")
    return tuple(_check_component(part) for part in raw_parts)


def _is_link_like(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PathPolicyError(f"无法检查路径 {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    return False


def child_path(root: str | Path, name: str, *, must_exist: bool = False) -> Path:
    """Resolve ``name`` below ``root`` under the path policy.

    Existing symlink/reparse components below (or at) the target are rejected;
    the final path is guaranteed to stay within ``root``.
    """
    root_path = Path(root)
    root_resolved = root_path.resolve()
    if _is_link_like(root_path):
        raise PathPolicyError(f"目标根目录不允许是符号链接: {root_path}")
    parts = validate_relative_parts(name)
    target = root_resolved.joinpath(*parts)
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise PathPolicyError(f"路径越界: {name!r}") from exc
    current = root_path
    for part in parts:
        current = current / part
        if _is_link_like(current):
            raise PathPolicyError(f"路径包含符号链接或重解析点: {current}")
    if must_exist and not target.exists():
        raise FileNotFoundError(str(target))
    return target


def safe_filename(name: str, fallback: str = "Project") -> str:
    """Return a single safe file name derived from an untrusted title.

    Invalid characters are replaced; trailing dots/spaces are stripped;
    Windows reserved device names are prefixed with ``_``.  This is for
    display titles where sanitization (not rejection) is appropriate; paths
    built from untrusted archive entries must use :func:`child_path`.
    """
    cleaned = _INVALID_CHARS_RE.sub("_", (name or "").strip())
    cleaned = cleaned.rstrip(" .")
    if len(cleaned) > _MAX_NAME_LEN:
        cleaned = cleaned[:_MAX_NAME_LEN].rstrip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    if cleaned in (".", ".."):
        cleaned = fallback
    return cleaned


@dataclass(frozen=True)
class ArchiveMember:
    name: str
    parts: tuple[str, ...]
    compressed_size: int
    file_size: int
    ratio: float


def inspect_archive(
    zf: zipfile.ZipFile,
    limits: ArchiveLimits | None = None,
) -> list[ArchiveMember]:
    """Validate zip member names and size limits before any extraction.

    Returns the validated member list.  Raises :class:`PathPolicyError` on
    traversal, links, encryption, duplicate normalized names, or size bombs.
    """
    limits = limits or ArchiveLimits()
    infos = zf.infolist()
    if len(infos) > limits.max_entries:
        raise PathPolicyError(f"压缩包条目数超限: {len(infos)} > {limits.max_entries}")
    total = 0
    seen: set[tuple[str, ...]] = set()
    members: list[ArchiveMember] = []
    for info in infos:
        name = info.filename
        is_dir = info.is_dir()
        check_name = name.rstrip("/\\") if is_dir else name
        parts = validate_relative_parts(check_name)
        key = tuple(p.lower() for p in parts)
        if key in seen:
            raise PathPolicyError(f"压缩包包含重复条目: {name!r}")
        seen.add(key)
        mode = info.external_attr >> 16
        if info.flag_bits & 0x1:
            raise PathPolicyError(f"压缩包禁止加密条目: {name!r}")
        if stat.S_ISLNK(mode):
            raise PathPolicyError(f"压缩包禁止符号链接条目: {name!r}")
        if is_dir:
            continue
        size = int(info.file_size)
        compressed = int(info.compress_size)
        if size < 0 or compressed < 0:
            raise PathPolicyError(f"压缩包条目大小非法: {name!r}")
        if size > limits.max_single_bytes:
            raise PathPolicyError(
                f"单文件解压大小超限: {name!r} ({size} > {limits.max_single_bytes})")
        total += size
        if total > limits.max_total_bytes:
            raise PathPolicyError(
                f"解压总大小超限: {total} > {limits.max_total_bytes}")
        ratio = (size / compressed) if compressed > 0 else (float("inf") if size else 0.0)
        if ratio > limits.max_compression_ratio:
            raise PathPolicyError(
                f"压缩比超限: {name!r} ({ratio:.1f} > {limits.max_compression_ratio})")
        members.append(ArchiveMember(name, parts, compressed, size, ratio))
    return members


def write_text_under(root: str | Path, name: str, text: str) -> Path:
    """Write UTF-8 LF text to a validated child path under ``root``."""
    target = child_path(root, name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return target


def iter_parts_names(parts: Iterable[str]) -> str:
    return "/".join(parts)
