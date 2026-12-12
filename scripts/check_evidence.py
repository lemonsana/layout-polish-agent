"""Validate the in-repo evidence pack (P1-15).

Checks: manifest schema, SHA-256 of every in-repo input, external
entries carry no vendored path, no forbidden file types under
``evidence/``, and CI runs the offline suite plus the demo.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_SUFFIXES = {".epro2", ".epcb2", ".esch2", ".eprj3", ".kicad_pcb", ".env"}
REQUIRED_FIELDS = {
    "id", "kind", "source", "license_status", "input_sha256",
    "command", "expected", "evidence_level",
}


def check(root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    manifest_path = root / "evidence" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"evidence/manifest.json unreadable: {exc}"]
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        problems.append("manifest.entries must be a non-empty list")
        entries = []
    seen_ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            problems.append(f"manifest entry is not an object: {entry!r}")
            continue
        missing = REQUIRED_FIELDS - set(entry)
        if missing:
            problems.append(f"{entry.get('id', '?')}: missing fields {sorted(missing)}")
        eid = str(entry.get("id", ""))
        if eid in seen_ids:
            problems.append(f"duplicate evidence id: {eid}")
        seen_ids.add(eid)
        sha = str(entry.get("input_sha256", ""))
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            problems.append(f"{eid}: input_sha256 is not a sha256 hex digest")
        input_path = entry.get("input_path")
        if input_path:
            p = root / str(input_path)
            if not p.is_file():
                problems.append(f"{eid}: in-repo input missing: {input_path}")
            elif hashlib.sha256(p.read_bytes()).hexdigest() != sha:
                problems.append(f"{eid}: sha256 mismatch for {input_path}")
        elif entry.get("kind") != "external_truth_table_only":
            problems.append(f"{eid}: entry without input_path must be external_truth_table_only")
    if not manifest.get("expected_skips_default_clone"):
        problems.append("manifest.expected_skips_default_clone is required")
    evidence_dir = root / "evidence"
    for p in sorted(evidence_dir.rglob("*")):
        if p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES:
            problems.append(f"forbidden vendored file under evidence/: {p.relative_to(root)}")
    for name in ("README.md", "truth-tables.md", "real-machine-checklist.md"):
        if not (evidence_dir / name).is_file():
            problems.append(f"evidence/{name} missing")
    ci = root / ".github" / "workflows" / "ci.yml"
    if not ci.is_file():
        problems.append(".github/workflows/ci.yml missing")
    else:
        text = ci.read_text(encoding="utf-8")
        for needle in ("unittest discover", "scripts/run_demo.py", "scripts/check_evidence.py"):
            if needle not in text:
                problems.append(f"CI workflow does not run: {needle}")
    return problems


def main() -> int:
    problems = check()
    if problems:
        for problem in problems:
            print(f"EVIDENCE CHECK FAILED: {problem}")
        return 1
    print("evidence pack OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
