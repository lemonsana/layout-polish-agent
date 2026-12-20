"""Permission four modes + experience-based auto review (stage 4).

read_only 只读（零写）/ authorized 授权更改（默认，逐项人工确认；批量批准
不计经验）/ auto_review 自动审查（≥30 次人工决定且跨 ≥3 会话或 ≥2 板解锁；
桶=动作×风险×对象类，Beta 后验 10% 下界，low n≥10/LB≥0.85、
medium n≥20/LB≥0.90，低置信回退逐项并标注理由；只记人工决定，
一次拒绝冻结桶）/ full_access 完全权限（保留事务回滚/状态重读/审计）。
硬清单永不自动永不学习：AGND/DGND 连接、地网合并、参考层、改电容值/
电源网、未确认铺铜、REVIEW/UNKNOWN；完全权限下硬清单仍需手动开关。
经验存本地 JSON（默认 ~/.layout_polish/repair_experience.json，路径可注入），
可清零、可分桶暂停/解冻。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PERMISSION_MODES = ("read_only", "authorized", "auto_review", "full_access")
_MODE_ALIASES = {
    "只读": "read_only", "只读模式": "read_only", "readonly": "read_only",
    "授权更改": "authorized", "授权": "authorized",
    "自动审查": "auto_review", "完全权限": "full_access", "full": "full_access",
}
HARD_ACTIONS = frozenset({
    "agnd_dgnd_connection", "ground_net_merge", "reference_layer_change",
    "unconfirmed_pour_modify", "capacitor_value_change", "power_net_change",
})
# Manual switch that can authorize a hard action in full_access/manual.
HARD_SWITCHES = {
    "agnd_dgnd_connection": "agnd_dgnd_connection",
    "ground_net_merge": "ground_net_merge",
    "reference_layer_change": "reference_layer_change",
    "unconfirmed_pour_modify": "unconfirmed_pour",
}
# action -> (risk, object_class); high risk never enters a bucket.
ACTION_RISK: dict[str, tuple[str, str]] = {
    "silkscreen_move": ("low", "silkscreen"), "chamfer_45": ("low", "track"),
    "gnd_via_landed": ("medium", "via"), "stitching_via": ("medium", "via"),
    "pour_modify": ("medium", "pour"), "layout_move": ("high", "component")}
UNLOCK_DECISIONS = 30
UNLOCK_SESSIONS = 3
UNLOCK_BOARDS = 2
_THRESHOLDS = {"low": (10, 0.85), "medium": (20, 0.90)}
UNFREEZE_STREAK = 5


def parse_permission_mode(value: Any) -> tuple[str, bool]:
    """(mode, explicit).  Unknown modes fail closed."""
    if value is None or str(value).strip() == "":
        return "authorized", False
    mode = _MODE_ALIASES.get(str(value).strip(),
                             str(value).strip().lower().replace("-", "_"))
    if mode not in PERMISSION_MODES:
        raise ValueError(
            f"未知权限模式：{value}（可选 {'/'.join(PERMISSION_MODES)}）")
    return mode, True


def bucket_key(action_id: str) -> tuple[str, str, str] | None:
    risk = ACTION_RISK.get(str(action_id or ""))
    if risk is None or risk[0] == "high":
        return None
    return (str(action_id), risk[0], risk[1])


def bucket_name(bucket: tuple[str, str, str]) -> str:
    return ":".join(bucket)


def hard_reasons(action_id: str, verdict: str) -> list[str]:
    reasons = []
    if str(action_id or "") in HARD_ACTIONS:
        reasons.append(f"硬清单动作 {action_id} 永不自动、永不学习")
    if str(verdict or "") in ("REVIEW", "UNKNOWN"):
        reasons.append(f"{verdict} 裁决永不自动、永不学习，只能逐项人工确认")
    if ACTION_RISK.get(str(action_id or ""), ("", ""))[0] == "high":
        reasons.append(f"高风险动作 {action_id} 不进经验桶（布局门另行约束）")
    return reasons


def _betacf(a: float, b: float, x: float) -> float:
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < 1e-300:
        d = 1e-300
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def _beta_cdf(x: float, a: float, b: float) -> float:
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                  + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def beta_lower_bound(approve: float, reject: float, q: float = 0.10) -> float:
    """Posterior q-quantile of Beta(1+approve, 1+reject) by bisection."""
    a, b = 1.0 + approve, 1.0 + reject
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if _beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0, 6)


def default_experience_path() -> Path:
    override = os.environ.get("LAYOUT_POLISH_EXPERIENCE_FILE")
    if override:
        return Path(override).expanduser()
    from layout_polish.state_dir import state_root
    return state_root() / "repair_experience.json"


class ExperienceStore:
    """Local JSON store of counted human decisions (learnable only)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path else default_experience_path()
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            self._data = {
                "version": 1,
                "decisions": list(raw.get("decisions") or []),
                "paused_buckets": list(raw.get("paused_buckets") or []),
                "events": list(raw.get("events") or []),
            } if isinstance(raw, dict) else {
                "version": 1, "decisions": [], "paused_buckets": [],
                "events": []}
        return self._data

    def _save(self) -> None:
        data = self._load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}"
                                  f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                           encoding="utf-8", newline="\n")
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def record_human_decision(
        self, *, action_id: str, verdict: str, decision: str,
        session_id: str, board_key: str, finding_id: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record one human decision; hard/REVIEW/high never learned."""
        if decision not in ("approve", "reject", "modified"):
            raise ValueError(f"未知人工决定：{decision}")
        bucket = bucket_key(action_id)
        hard = hard_reasons(action_id, verdict)
        if bucket is None or hard:
            return {"recorded": False,
                    "reason": "; ".join(hard) or f"动作 {action_id} 不进经验桶"}
        entry = {
            "ts": float(now if now is not None else time.time()),
            "session_id": str(session_id or "unspecified"),
            "board_key": str(board_key or "unspecified"),
            "finding_id": str(finding_id or ""),
            "action_id": action_id, "bucket": bucket_name(bucket),
            "risk": bucket[1], "object_class": bucket[2],
            "decision": decision,
        }
        self._load()["decisions"].append(entry)
        self._save()
        return {"recorded": True, "bucket": entry["bucket"]}

    def unlock_status(self) -> dict[str, Any]:
        decisions = self._load()["decisions"]
        sessions = {d["session_id"] for d in decisions}
        boards = {d["board_key"] for d in decisions}
        unlocked = (len(decisions) >= UNLOCK_DECISIONS
                    and (len(sessions) >= UNLOCK_SESSIONS
                         or len(boards) >= UNLOCK_BOARDS))
        return {"human_decisions": len(decisions),
                "sessions": len(sessions), "boards": len(boards),
                "required_decisions": UNLOCK_DECISIONS,
                "required_sessions_or_boards":
                    f"≥{UNLOCK_SESSIONS} 会话或 ≥{UNLOCK_BOARDS} 板",
                "unlocked": unlocked}

    def bucket_status(self, bucket: tuple[str, str, str]) -> dict[str, Any]:
        name = bucket_name(bucket)
        rows = [d for d in self._load()["decisions"] if d["bucket"] == name]
        approve = sum(1 for d in rows if d["decision"] == "approve")
        reject = sum(1 for d in rows if d["decision"] == "reject")
        modified = sum(1 for d in rows if d["decision"] == "modified")
        lb = beta_lower_bound(approve + 0.5 * modified,
                              reject + 0.5 * modified)
        # Freeze: a rejection freezes until UNFREEZE_STREAK consecutive
        # human approvals after it, or a manual unfreeze event.
        frozen, streak = False, 0
        unfreeze_ts = max(
            (float(e.get("ts") or 0) for e in self._load()["events"]
             if e.get("type") == "unfreeze" and e.get("bucket") == name),
            default=0.0)
        for row in rows:
            if row["decision"] == "reject" and row["ts"] > unfreeze_ts:
                frozen, streak = True, 0
            elif frozen and row["decision"] == "approve":
                streak += 1
                if streak >= UNFREEZE_STREAK:
                    frozen = False
        paused = name in self._load()["paused_buckets"]
        min_n, min_lb = _THRESHOLDS[bucket[1]]
        reasons = []
        if paused:
            reasons.append(f"经验桶 {name} 已被人工暂停")
        if frozen:
            reasons.append(f"经验桶 {name} 因人工拒绝被冻结"
                           f"（解冻需连续 {UNFREEZE_STREAK} 次人工批准，"
                           f"当前连续 {streak} 次，或手动解冻）")
        if len(rows) < min_n:
            reasons.append(f"该类动作人工决定仅 {len(rows)}/{min_n} 次")
        if lb < min_lb:
            reasons.append(f"置信下界 {lb:.2f} < {min_lb:.2f}"
                           f"（批准 {approve}、拒绝 {reject}、改后批准 {modified}）")
        return {"bucket": name, "action_id": bucket[0], "risk": bucket[1],
                "object_class": bucket[2], "n": len(rows),
                "approve": approve, "reject": reject, "modified": modified,
                "confidence_lb": lb, "min_n": min_n, "min_lb": min_lb,
                "frozen": frozen, "paused": paused,
                "qualified": not reasons, "fallback_reasons": reasons}

    def summary(self) -> dict[str, Any]:
        buckets = sorted({d["bucket"] for d in self._load()["decisions"]}
                         | set(self._load()["paused_buckets"]))
        statuses = []
        for name in buckets:
            parts = tuple(name.split(":"))
            if len(parts) == 3:
                statuses.append(self.bucket_status(parts))  # type: ignore[arg-type]
        out = {"store_path": str(self.path),
               "unlock": self.unlock_status(), "buckets": statuses}
        out["snapshot_hash"] = hashlib.sha256(json.dumps(
            {k: out[k] for k in ("unlock", "buckets")},
            ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return out

    def clear(self, bucket: str | None = None) -> dict[str, Any]:
        data = self._load()
        if bucket:
            before = len(data["decisions"])
            data["decisions"] = [d for d in data["decisions"]
                                 if d["bucket"] != bucket]
            data["paused_buckets"] = [b for b in data["paused_buckets"]
                                      if b != bucket]
            removed = before - len(data["decisions"])
        else:
            removed = len(data["decisions"])
            data["decisions"], data["paused_buckets"] = [], []
        data["events"].append({"type": "clear", "bucket": bucket or "*",
                               "ts": time.time(), "removed": removed})
        self._save()
        return {"cleared_bucket": bucket or "*", "removed_decisions": removed,
                **self.summary()}

    def set_paused(self, bucket: str, paused: bool) -> dict[str, Any]:
        data = self._load()
        paused_list = set(data["paused_buckets"])
        (paused_list.add if paused else paused_list.discard)(bucket)
        data["paused_buckets"] = sorted(paused_list)
        data["events"].append({"type": "pause" if paused else "unpause",
                               "bucket": bucket, "ts": time.time()})
        self._save()
        return self.summary()

    def unfreeze(self, bucket: str) -> dict[str, Any]:
        self._load()["events"].append(
            {"type": "unfreeze", "bucket": bucket, "ts": time.time()})
        self._save()
        return self.summary()


@dataclass
class PermissionDecision:
    allowed: bool
    mode: str
    effective_mode: str
    reason: str
    missing: str = ""
    basis: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "mode": self.mode,
                "effective_mode": self.effective_mode, "reason": self.reason,
                "missing": self.missing, "basis": self.basis}


def evaluate_permission(
    mode: str, *, action_id: str, verdict: str,
    store: ExperienceStore | None = None,
    human_decision: str | None = None,
    explicit_selected: bool = False, batch_selected: bool = False,
    manual_switches: Any = (),
) -> PermissionDecision:
    """Decide one repair item under a permission mode.  Fail closed.

    ``explicit_selected`` = the user picked this finding_id (per-item
    approval); ``batch_selected`` = select-all candidate pool.
    """
    switches = {str(s) for s in (manual_switches or ())}
    hard = hard_reasons(action_id, verdict)
    bucket = bucket_key(action_id)
    basis: dict[str, Any] = {"action_id": action_id, "verdict": verdict,
                             "hard_reasons": hard}
    if mode == "read_only":
        return PermissionDecision(
            False, mode, mode, "只读模式零写：仅可预演，不执行任何修复",
            "read_only", basis)
    if human_decision == "reject":
        basis["decision"] = "human_reject"
        return PermissionDecision(
            False, mode, "authorized", "人工已拒绝该项，不执行",
            "human_rejected", basis)
    human_approved = human_decision in ("approve", "modified") or explicit_selected
    if hard:
        switch = HARD_SWITCHES.get(str(action_id or ""))
        if mode == "full_access" and switch and switch in switches \
                and verdict not in ("REVIEW", "UNKNOWN"):
            basis["decision"] = "full_access_manual_switch"
            return PermissionDecision(
                True, mode, mode,
                f"完全权限 + 手动开关 {switch} 已打开，硬清单动作放行"
                "（仍保留事务回滚/状态重读/审计）", "", basis)
        if human_approved and mode in ("authorized", "auto_review"):
            basis["decision"] = "human_approve_hard"
            return PermissionDecision(
                True, mode, "authorized",
                "硬清单/REVIEW/UNKNOWN 仅逐项人工确认放行，不学习；"
                + "; ".join(hard), "", basis)
        return PermissionDecision(
            False, mode, "authorized",
            "回退逐项审批：" + "; ".join(hard)
            + ("；完全权限下还须手动开关 " + switch if switch else ""),
            "hard_list", basis)
    if mode == "authorized":
        if human_approved:
            basis["decision"] = "human_approve"
            return PermissionDecision(
                True, mode, mode, "授权更改：逐项人工确认已放行", "", basis)
        if batch_selected:
            basis["decision"] = "batch_approve_not_counted"
            return PermissionDecision(
                True, mode, mode,
                "授权更改：显式批量批准放行（不计逐项经验）", "", basis)
        return PermissionDecision(
            False, mode, mode, "授权更改须逐项人工确认（选中 finding_id）",
            "per_item_approval", basis)
    if mode == "full_access":
        basis["decision"] = "full_access"
        return PermissionDecision(
            True, mode, mode,
            "完全权限放行（事务回滚/状态重读/审计仍保留）", "", basis)
    # auto_review
    if human_approved:
        basis["decision"] = "human_approve"
        return PermissionDecision(
            True, mode, "authorized",
            "自动审查下该项已逐项人工确认，按人工决定执行并记录", "", basis)
    store = store or ExperienceStore()
    unlock = store.unlock_status()
    basis["unlock"] = unlock
    if not unlock["unlocked"]:
        return PermissionDecision(
            False, mode, "authorized",
            f"自动审查未解锁（人工决定 {unlock['human_decisions']}/"
            f"{UNLOCK_DECISIONS}，跨 {unlock['sessions']} 会话/"
            f"{unlock['boards']} 板，须 ≥{UNLOCK_SESSIONS} 会话或 "
            f"≥{UNLOCK_BOARDS} 板），回退逐项审批",
            "auto_review_locked", basis)
    assert bucket is not None  # non-hard, non-high => bucket exists
    status = store.bucket_status(bucket)
    basis["bucket_status"] = status
    if status["qualified"]:
        basis["decision"] = "auto_execute"
        return PermissionDecision(
            True, mode, mode,
            f"自动审查放行：桶 {status['bucket']} 人工决定 n={status['n']}"
            f"（批准 {status['approve']}/拒绝 {status['reject']}），"
            f"置信下界 {status['confidence_lb']:.2f} ≥ {status['min_lb']:.2f}",
            "", basis)
    return PermissionDecision(
        False, mode, "authorized",
        "自动审查低置信回退逐项审批：" + "；".join(status["fallback_reasons"]),
        "auto_review_fallback", basis)
